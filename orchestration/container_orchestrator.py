# -*- coding: utf-8 -*-
"""Container Orchestrator — main entry point for single-container execution.

[v112] Consensus R1 prompt injects a hard ASCII package-name constraint
(Java `[a-z0-9_.]` / Node `[a-z0-9_-]`) so agents avoid unicode / 中文
package names that break ``mvn compile`` and ``npm install``. See
``_ascii_pkg_rule`` inside ``_run_consensus``.

Runs inside a single ECS Fargate container and orchestrates the full
multi-agent execution lifecycle via TaskBoard-driven architecture:

    Phase A: Init git repo + create ProjectTaskBoard
    Phase B: Start agent processes (scaffold on main, others on worktrees)
    Phase B.5: Planning Phase — agents propose plans, AA reviews coverage
    Phase C: Execute TaskGraph via A2A over localhost (agents see global context)
    Phase D: Merge all agent branches
    Phase E: Per-requirement acceptance validation
    Phase F: Upload artifacts to S3
    Phase G: Report result

Configuration is passed via environment variables:
    ORCHESTRATOR_CONFIG_B64: Base64-encoded JSON config
    CONFIG_FILE: Path to JSON config file (alternative)
    REDIS_URL: Redis URL for SSE event publishing
    EXECUTION_ROUND_ID: UUID of the execution round
    TENANT_ID: UUID of the tenant
    PROJECT_ID: Project ID string

Usage::

    python -m orchestration.container_orchestrator
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import sys
import time
import uuid
from collections import defaultdict
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logging.basicConfig(
    level=logging.INFO,
    format="[Orchestrator] %(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger(__name__)


# v139 — async logging via QueueHandler + thread listener.
#
# v131 491 R2 + v137 335 R1 froze the event loop with NO heartbeat,
# NO watchdog kill log.  Suspect: under high tool_use volume, every
# `logger.info(...)` performs a sync `write(stdout)` which can block
# when ECI's containerd log driver back-pressures.  Each blocked log
# call holds the event loop's call frame open, starving every
# coroutine.  Routing all log records through a bounded queue +
# dedicated writer thread decouples logging latency from the loop —
# even if stdout pauses for 60s, the loop keeps scheduling.
def _install_async_log_listener() -> None:
    """Replace root logger's handlers with a QueueHandler so logger
    calls are O(1) on the event loop thread.  A dedicated daemon
    listener thread drains the queue and writes to the original
    handlers (stdout / file) — slow IO there is harmless."""
    import queue as _queue
    from logging.handlers import QueueHandler, QueueListener

    root = logging.getLogger()
    # Capture current handlers (stdout from basicConfig, possibly the
    # file handler installed in main()).  These will be the actual
    # output sinks for the listener thread.
    sink_handlers = list(root.handlers)
    if any(isinstance(h, QueueHandler) for h in sink_handlers):
        return  # already installed
    # Bounded queue: 100k records is ~50MB worst-case, plenty of
    # headroom but not unbounded.  When full, queue.put_nowait raises
    # Full and we silently drop — better than blocking the loop.
    log_queue: "_queue.Queue[Any]" = _queue.Queue(maxsize=100_000)
    qh = QueueHandler(log_queue)
    qh.setLevel(logging.DEBUG)
    # Replace handlers atomically.
    for h in sink_handlers:
        root.removeHandler(h)
    root.addHandler(qh)
    listener = QueueListener(log_queue, *sink_handlers, respect_handler_level=True)
    listener.start()
    # Stash on module so it isn't GC'd; v139_log_listener also
    # exposed for tests / shutdown hooks.
    global v139_log_listener
    v139_log_listener = listener
    # Drop policy: monkey-patch QueueHandler.enqueue to swallow Full.
    _orig_enqueue = qh.enqueue

    def _safe_enqueue(record: Any) -> None:
        try:
            log_queue.put_nowait(record)
        except _queue.Full:
            # Cannot log the drop (would re-enter); track via counter.
            global v139_log_drops
            v139_log_drops += 1

    qh.enqueue = _safe_enqueue  # type: ignore


v139_log_listener = None  # type: ignore[assignment]
v139_log_drops = 0


# v139 — event loop stall detector (independent OS thread).
#
# Same threat model as the per-phase ClaudeRunner thread watchdog
# (v138) but at the orchestrator level.  Continuously prints the
# observed sleep delta from a non-asyncio thread; if delta exceeds
# the expected sleep by more than 5s, the event loop is starving.
# Output goes through stderr (also async-queued by v139_log_listener)
# so it survives loop freeze if the freeze is logger-related, but
# even when the listener is also stuck, the thread itself keeps
# accumulating timestamps in memory for post-mortem.
def _start_event_loop_stall_detector(
    interval: float = 1.0, threshold: float = 5.0,
) -> None:
    import threading as _threading
    import time as _time

    last_ts = _time.monotonic()

    def _detect() -> None:
        nonlocal last_ts
        while True:
            _time.sleep(interval)
            now = _time.monotonic()
            delta = now - last_ts
            last_ts = now
            if delta > interval + threshold:
                logger.error(
                    "[v139 STALL] event loop or logger lagged by "
                    "%.1fs (threshold %.1fs).  Possible deadlock; "
                    "asyncio.sleep callbacks deferred.  Recent log "
                    "drops=%d.",
                    delta, interval + threshold, v139_log_drops,
                )

    t = _threading.Thread(
        target=_detect, daemon=True, name="v139-stall-detector",
    )
    t.start()


# [v121-B] Monkey-patch anthropic SDK to disable thinking globally.
# DashScope qwen models return `thinking` content blocks on reasoning
# tasks (large prompts, tool_use with complex plan). anthropic SDK
# 0.95's response parser hangs when the DashScope-formatted thinking
# block is non-standard. Root cause of v117.3/v118/v120 R2 PlanCall
# silent hang (43-67min). Repro: curl same prompt returns 40s 200 OK
# (with thinking), 24s 200 OK (without thinking); anthropic SDK 43min+
# no return. Fix: force thinking=disabled via extra_body on every
# AsyncMessages.create call.
#
# [v121-B-2] DeepSeek v4 Pro returns the SAME [thinking, text] content
# shape by default, but _anthropic_model.py uses the SYNC client when
# stream=False (to avoid httpx AsyncClient GC leaks in Celery prefork
# workers) — so the async-only patch above misses every non-stream call.
# Symptom on round 161 (DeepSeek): every Planning LLM call returned
# empty error → "Planning LLM call failed: " and "phantom dep dropped
# 14-23" because the parser got the thinking block as its only readable
# output. Fix: extend the same patch to the sync Messages.create.
try:
    from anthropic.resources.messages import AsyncMessages as _AsyncMessages
    _original_messages_create = _AsyncMessages.create

    async def _v121b_no_thinking_create(self, *args, **kwargs):
        if "thinking" not in kwargs:
            extra = dict(kwargs.get("extra_body") or {})
            extra.setdefault("thinking", {"type": "disabled"})
            kwargs["extra_body"] = extra
        return await _original_messages_create(self, *args, **kwargs)

    _AsyncMessages.create = _v121b_no_thinking_create

    # [v121-B-2] Sync path — used by _anthropic_model.py when stream=False
    # (the majority of planning / consensus / per-req scoring calls).
    from anthropic.resources.messages import Messages as _SyncMessages
    _original_sync_messages_create = _SyncMessages.create

    def _v121b_no_thinking_sync_create(self, *args, **kwargs):
        if "thinking" not in kwargs:
            extra = dict(kwargs.get("extra_body") or {})
            extra.setdefault("thinking", {"type": "disabled"})
            kwargs["extra_body"] = extra
        return _original_sync_messages_create(self, *args, **kwargs)

    _SyncMessages.create = _v121b_no_thinking_sync_create
    logger.info(
        "[v121-B] anthropic Messages.create patched (async+sync, "
        "thinking=disabled via extra_body)",
    )
except Exception as _v121b_exc:  # noqa: BLE001
    logger.warning(
        "[v121-B] anthropic monkey-patch failed: %r", _v121b_exc,
    )


# Agent templates that imply an independent deployment unit — each
# distinct category of these templates in a team must map to its own
# repo in consensus.repos.  Non-deployable templates (design, research,
# qa) share repos with the deployable team members.
# Update this set when adding new deployable agent categories.
_DEPLOYABLE_TEMPLATES = frozenset({
    "code-frontend", "code-backend", "code-mobile",
    "code-cli", "code-data", "code-infra",
})


# Keyword sets used to infer a repo's deployable category from its
# ``name`` + ``framework`` fields, so we can validate that Manager
# consensus assigned each agent to the correct repo category.
# Extend these sets when new frameworks are observed in the wild.
_REPO_CATEGORY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "code-frontend": (
        "frontend", "front-end", "web", "client", "ui",
        "react", "vue", "vite", "svelte", "angular",
        "next", "nuxt", "remix", "astro", "tailwind",
    ),
    "code-backend": (
        "backend", "back-end", "api", "server",
        "express", "fastapi", "spring", "django", "flask",
        "gin", "echo", "fiber", "rails", "laravel",
        "koa", "hapi", "nestjs",
    ),
    "code-mobile": (
        "mobile", "android", "ios", "flutter",
        "react-native", "expo", "kotlin", "swift",
    ),
    "code-cli": ("cli", "command-line", "cobra", "click"),
    "code-data": ("etl", "pipeline", "airflow", "dagster", "spark"),
    "code-infra": ("infra", "terraform", "ansible", "helm", "k8s"),
}


# v115-2a: task-level retry with exponential backoff
_V115_RETRY_BACKOFF = [60, 120]  # seconds between retry 1 → 2
_V115_MAX_RETRIES = 2


# v107.1 C — end-of-task-description recap.  CLAUDE.md has attention
# dilution problems on long sessions (agent obeys rule 1 but drifts
# back to naked `npm run dev` after many subtasks).  Appending a
# one-paragraph BLOCKING recap to every pushed/inserted task puts the
# strongest rules at the position with the highest attention in the
# task prompt (end-of-context).

_TASK_RULES_RECAP = (
    "\n\n---\n"
    "⛔ **BLOCKING（再次提醒）**：\n"
    "- 启动长驻服务**只用** `svc-start <name> $MY_SERVICE_PORT "
    "<cwd> <cmd> --port $MY_SERVICE_PORT`。禁止 `nohup npm run dev` "
    "/ `vite` / `uvicorn` 裸命令。\n"
    "- 禁止 `find /proc + kill`、`killall`、`pkill -9 -f <短词>`。"
    "清服务 `svc-stop <name>`，清端口 `fuser -k <port>/tcp`，"
    "只杀精确 `pkill -f \"vite --port 5173\"`。\n"
    "- HTTP handler 入参 **必须** schema 校验（zod/pydantic/@Valid），"
    "失败返 400 含 field list。禁 500 + stack。\n"
    "- 服务端口以 `/workspace/shared/services.json` 为硬合同；"
    "Vite 必须 `strictPort: true`。\n"
    "- 写 `fetch('/api/xxx')` 前先 edit `/workspace/shared/contracts/"
    "api_spec.json` 声明该 path。"
    "未声明的 URL 会被 PreCheck flag 进下轮 feedback。\n"
)


# v108 T7 — Manager R2 synthesis prompt addendum for collaborative
# action items.  When acceptance produces per-requirement failures
# whose affected_files span multiple agents, the fix-round
# acceptance_feedback carries ``collaborative=true`` entries.  This
# instruction tells Manager to decompose each such entry into a
# leader + follower plan with ``fine_dep`` ordering, so only the
# leader touches the contract first and followers wait for their
# hand-off via ``ask_peer``.  Exposed at module level so tests can
# assert it's wired into the consensus prompt.
_MANAGER_R2_COLLABORATIVE_INSTRUCTION = (
    "\n"
    "### Collaborative action items（v108 T7）\n"
    "\n"
    "acceptance_feedback / action_items 里如有带 `collaborative: true` "
    "标记的条目，说明该 item 涉及多个 agent 协作（affected_files 跨 "
    "多个 agent 的仓库）。**绝不能拆成 N 个独立子任务各自修**——容易 "
    "陷入 half-done：一边改完一边没动，整条链路仍然不通。\n"
    "\n"
    "对每一条这类 item，你必须在 per-agent plan 里：\n"
    "1. 选一个 **leader agent**（通常是 contract owner / change 源头），"
    "由它先改 shared_contract / api_spec.json / 接口定义\n"
    "2. 为其他 involved_agents 产出 **follower 子任务**，描述基于 "
    "leader 的改动做什么（更新调用方、对齐 payload、加/删字段等）\n"
    "3. 在 R5 fine_dep 阶段声明 follower → leader 的依赖，"
    "确保 follower 等 leader done 才启动\n"
    "4. leader 完成修改后使用 `ask_peer` 通知各个 follower，"
    "follower 收到后开始自己的子任务\n"
    "\n"
    "输出的 per-agent plan 必须体现 leader/follower 结构——reviewer "
    "会检查 collaborative item 是否被真正拆解，未拆解直接驳回。\n"
)


def _append_rules_recap(task: dict) -> dict:
    """v107.1 C — append blocking-rules recap to task.description.

    Only appended if not already present (idempotent; safe against
    board re-push scenarios).  Returns a new dict; caller should
    replace the original.
    """
    if not isinstance(task, dict):
        return task
    # v126 T7 fix: plan-critique synthetic tasks must receive the bare
    # planner_prompt; appending leader/follower rules conflicts with the
    # "output only JSON" contract in SECTION_PLAN_CRITIQUE.
    meta = task.get("metadata") or {}
    if str(meta.get("plan_critique_plan_only", "")).lower() == "true":
        return task
    # critic-in-sidecar (Task 2): same rationale as plan_only — critic
    # prompt is read-only and must not be polluted with leader/follower
    # collaboration rules.
    if str(meta.get("plan_critique_critic", "")).lower() == "true":
        return task
    desc = task.get("description") or ""
    if "BLOCKING（再次提醒）" in desc:
        return task
    return {**task, "description": desc + _TASK_RULES_RECAP}


# ── v126 T7: plan-critique integration helpers ──────────────────────

def _should_run_plan_critique(config: dict, subtask: dict) -> bool:
    """Trigger plan-critique only on fix rounds (R2+) with explicit opt-in.

    Opt-out: task metadata.skip_plan_critique = "true" disables for
    specific subtasks (used by verify-deliver synthetic task).

    Rollback kill-switch (v126 T11): ``config["disable_plan_critique"]
    = True`` soft-disables plan-critique globally without requiring a
    code change; used by the documented rollback procedure.
    """
    # v126 T11: rollback kill switch — no code change needed to disable
    if config.get("disable_plan_critique", False):
        return False
    if not config.get("_incremental_round", False):
        return False
    meta = subtask.get("metadata") or {}
    if str(meta.get("skip_plan_critique", "")).lower() == "true":
        return False
    return True


def _inject_plan_critique_result(original_description: str, adversarial_result) -> str:
    """Prepend plan-critique outcome to subtask description for the agent.

    For pass: tag [PLAN_CRITIQUE_PASSED] + include the critic-approved
    plan steps (which the agent MUST follow) and mitigations.

    For force_pass: tag [PLAN_CRITIQUE_FORCE_PASS] + include unresolved
    counterexamples as a strong warning, the planner's final (still
    contested) plan, and any declared mitigations.

    v143: include plan steps in the banner.  Earlier behavior emitted
    only mitigations + CE — the critic-revised plan steps were never
    shown to the worker, so 5-iter adversarial revisions produced a
    `final_plan.plan` that the worker never read.  Worker then
    reverse-engineered its own implementation from the raw subtask
    description, defeating the purpose of plan-critique.
    """
    plan = adversarial_result.final_plan or {}
    mitigations = plan.get("mitigations") or {}
    mitig_lines = "\n".join(f"- {rid}: {txt}" for rid, txt in mitigations.items())
    plan_steps = plan.get("plan") or []
    if isinstance(plan_steps, list) and plan_steps:
        step_lines: list[str] = []
        for s in plan_steps:
            if not isinstance(s, dict):
                continue
            num = s.get("step", "?")
            action = s.get("action", "?")
            fp = s.get("file") or "-"
            what = (s.get("what") or "").strip()
            step_lines.append(f"  {num}. {action} `{fp}` — {what}")
        plan_block = "\n".join(step_lines) if step_lines else "(no plan steps)"
    else:
        plan_block = "(no plan steps)"
    rationale = (plan.get("rationale") or "").strip()

    if adversarial_result.verdict == "force_pass":
        rc = adversarial_result.root_cause or {}
        ces = rc.get("unresolved_counterexamples", [])
        ce_lines = "\n".join(
            f"- [{c.get('target_req', '?')}] {c.get('evidence', '?')}"
            for c in ces[:10]
        )
        banner = (
            f"[PLAN_CRITIQUE_FORCE_PASS] (iter={adversarial_result.iterations})\n"
            "对抗循环 cap 耗尽 — orchestrator 已放行,但 critic 仍有 "
            "未消解攻击点。请尽量遵循下面的 plan,并避开 CE 列出的失败路径。\n\n"
            "## Critic 改良后的 plan (你修改代码时按这些步骤执行)\n"
            f"{plan_block}\n\n"
            f"理由: {rationale or '(none)'}\n\n"
            "## Critic 未消解的攻击点 (尽量避开)\n"
            f"{ce_lines or '(none)'}\n\n"
            "## 你声明的 mitigations\n"
            f"{mitig_lines or '(none)'}\n\n"
            "---\n"
        )
    else:
        banner = (
            f"[PLAN_CRITIQUE_PASSED] (iter={adversarial_result.iterations})\n"
            "critic 已审查通过。**严格按以下 plan 步骤** 执行修改,"
            "不要 reverse-engineer 自己的方案:\n\n"
            "## Plan 步骤 (must follow)\n"
            f"{plan_block}\n\n"
            f"理由: {rationale or '(none)'}\n\n"
            "## 不能破坏的 mitigations\n"
            f"{mitig_lines or '(none)'}\n\n"
            "---\n"
        )
    return banner + original_description


# Module-level paths used by _run_plan_critique_for_subtask to fetch
# cross-agent context for the critic prompt. Module-level so tests
# can monkeypatch; env vars allow ops to redirect.
_API_SPEC_PATH = os.environ.get(
    "HIVECORE_API_SPEC_PATH",
    "/workspace/shared/contracts/api_spec.json",
)
_FIX_STRATEGY_FILENAME = "fix_strategy.json"


async def _run_plan_critique_for_subtask(
    orchestrator_self,
    agent_id: str,
    subtask: dict,
    passed_reqs_snapshot: list[dict],
    regression_playbook: list[str],
    agent_repo_path: str,
):
    """Wrapper: invoke run_adversarial_loop with orchestrator's resources.

    Returns AdversarialResult or None on setup failure (treat as skip).
    """
    from orchestration._plan_critique import run_adversarial_loop
    from orchestration._plan_critique_a2a import A2ACriticRunner

    # cli_config still drives the Pass 2 anthropic formatter
    # (orchestrator side, mechanical prose→JSON). The Pass 1 critic
    # LLM now runs in the worker sidecar via _invoke_agent_for_critic
    # (Task 2), so the sidecar's own llm_config applies there — no
    # local ClaudeRunner needed.
    llm_config = orchestrator_self.config.get("llm_config", {}) or {}
    cli_config = dict(llm_config)
    acceptance_cfg = (
        orchestrator_self.config.get("acceptance_llm_config", {}) or {}
    )
    if acceptance_cfg.get("anthropic_api_key"):
        cli_config.update(acceptance_cfg)
    cli_config["disable_thinking"] = True
    sse = getattr(orchestrator_self, "sse", None)

    async def _critic_invoker(prompt: str) -> str:
        """Push critic prompt to worker sidecar and return text reply.

        Sidecar imposes its own idle_timeout (180s, set by Task 3
        _handle_critic_query). Orchestrator-side a2a poll uses 300s
        as outer wall-clock — generous so sidecar stops critic first.
        """
        return await orchestrator_self._invoke_agent_for_critic(
            agent_id=agent_id,
            critic_prompt=prompt,
            timeout=300.0,  # explicit; sidecar critic limited to 180s anyway
        )
    critic_runner = A2ACriticRunner(_critic_invoker)

    async def planner_invoker(prompt: str) -> str:
        """Call planner agent via existing A2A push_tasks_to_agent + wait."""
        return await orchestrator_self._invoke_agent_for_plan(
            agent_id=agent_id,
            planner_prompt=prompt,
        )

    # Build observability sinks — v126 T11 wires to real orchestrator
    # resources: ContainerSSEBridge._publish (sync) + module-level
    # _upload_bytes (sync). Both are wrapped in asyncio.to_thread so
    # they don't block the orchestrator event loop.
    round_id = orchestrator_self.config.get("execution_round_id", "")
    tenant = orchestrator_self.config.get("tenant_id", "default")
    project = orchestrator_self.config.get("project_id", "default")
    subtask_id = subtask.get("task_id", "unknown")

    async def event_sink(event):
        """Publish plan-critique event via the ContainerSSEBridge.

        Uses ``sse._publish`` (sync) which routes to Redis pub/sub +
        history list + optional Centrifugo — same channels used by
        every other orchestrator event.
        """
        if sse is None or not hasattr(sse, "_publish"):
            return
        try:
            await asyncio.to_thread(sse._publish, "plan_critique_progress", event)
        except Exception as exc:
            logger.warning("[v126 T11] event_sink failed: %s", exc)

    async def artifact_sink(artifact, iter_idx, data):
        """Upload plan-critique artifact to S3/OSS via _upload_bytes.

        ``_upload_bytes`` is a module-level sync function (defined
        around line 1341 of this file); wrapped with asyncio.to_thread
        to avoid blocking the event loop during network I/O.
        """
        from orchestration._plan_critique import build_oss_key
        key = build_oss_key(tenant, project, round_id, subtask_id,
                            iter_idx, artifact)
        payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        try:
            await asyncio.to_thread(
                _upload_bytes, key, payload, "application/json",
            )
        except Exception as exc:
            logger.warning("[v126 T11] oss upload failed for %s: %s", key, exc)

    # Inject cross-agent context that critic running inside the
    # sidecar may not see. Sidecar critic has cwd = worker
    # working_dir; /workspace/shared is mounted but contracts/
    # fix_strategy aren't part of the worker's natural read flow.
    # Spec: docs/superpowers/specs/2026-04-26-critic-in-sidecar-design.md
    extra_playbook: list[str] = list(regression_playbook or [])

    # 1. fix_strategy: read from /workspace/shared/fix_strategy.json
    # (written by consensus at line ~12446). Summarizes repos that
    # are locked for this fix round.
    shared_dir = getattr(orchestrator_self, "_shared_dir", None)
    if shared_dir:
        fix_strategy_path = os.path.join(
            shared_dir, _FIX_STRATEGY_FILENAME,
        )
        try:
            with open(fix_strategy_path, "r", encoding="utf-8") as f:
                fix_strategy = json.load(f)
            repos = fix_strategy.get("repos") or []
            valid_repos = [r for r in repos[:4] if isinstance(r, dict)]
            if valid_repos:
                repos_summary = ", ".join(
                    f"{r.get('name','?')}"
                    f"({r.get('framework','?')},"
                    f"port={r.get('port','?')})"
                    for r in valid_repos
                )
                extra = (
                    f" (+{len(repos) - 4} more)"
                    if len(repos) > 4 else ""
                )
                extra_playbook.append(
                    f"[fix_strategy] repos: {repos_summary}{extra}"
                )
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            pass

    # 2. contracts: frozen endpoints critic must NOT alter
    try:
        with open(_API_SPEC_PATH, "r", encoding="utf-8") as f:
            api_spec = json.load(f)
        # api_spec may be serialized as a list (e.g. endpoint array) instead
        # of an OpenAPI-style dict; tolerate without raising AttributeError.
        paths = api_spec.get("paths", {}) if isinstance(api_spec, dict) else {}
        if isinstance(paths, dict) and paths:
            endpoints = []
            for path, methods in list(paths.items())[:10]:
                # Defense vs malformed schema: methods must be dict
                if not isinstance(methods, dict):
                    continue
                ms = ",".join(
                    str(m).upper()
                    for m in methods.keys()
                    if isinstance(m, str)
                )
                # Markdown safety: strip newlines/backticks from path
                safe_path = (
                    str(path).replace("\n", " ").replace("`", "")[:120]
                )
                endpoints.append(f"{ms} {safe_path}")
            if endpoints:
                extra = (
                    f" (+{len(paths) - 10} more)"
                    if len(paths) > 10 else ""
                )
                extra_playbook.append(
                    "[contracts] frozen endpoints (do not alter): "
                    + " | ".join(endpoints) + extra
                )
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass

    try:
        return await run_adversarial_loop(
            planner_invoker=planner_invoker,
            critic_runner=critic_runner,
            cwd=agent_repo_path,
            subtask_description=subtask.get("description", ""),
            passed_reqs_snapshot=passed_reqs_snapshot,
            regression_playbook=extra_playbook,
            cli_config=cli_config,
            cap=5,
            event_sink=event_sink,
            artifact_sink=artifact_sink,
            round_id=round_id,
            subtask_id=subtask_id,
        )
    except Exception as exc:
        logger.error("[v126 T7] run_adversarial_loop failed for %s/%s: %s",
                     agent_id, subtask.get("task_id"), exc)
        return None


def _agent_workspace_path(orchestrator_self, agent_id: str) -> str:
    """Return the agent's workspace repo path.

    Falls back to /workspace when agent_id has no recorded repo — critic
    then reads the whole workspace which is still safer than crashing.
    """
    mapping = getattr(orchestrator_self, "_agent_repo_map", {}) or {}
    return mapping.get(agent_id) or "/workspace"


class _PlanCritiqueDegradationTracker:
    """Per-round counter; flips to degraded once fail rate > threshold.

    Rationale: if half the plan-critique invocations return None (setup
    failure, import error, missing ClaudeRunner, etc.) there is a
    systemic problem and the round should skip plan-critique entirely
    rather than block forever.

    Thread-safety: orchestrator is single-event-loop; no lock needed.
    """

    def __init__(self, threshold: float = 0.5, min_samples: int = 4):
        self.threshold = threshold
        self.min_samples = min_samples
        self._success = 0
        self._failure = 0

    def record(self, success: bool) -> None:
        if success:
            self._success += 1
        else:
            self._failure += 1

    def is_degraded(self) -> bool:
        total = self._success + self._failure
        if total < self.min_samples:
            return False
        return (self._failure / total) > self.threshold

    def stats(self) -> dict:
        return {"success": self._success, "failure": self._failure}


def _canonicalize_agent_id(aid: str) -> str:
    """Normalize agent id for fuzzy matching.

    LLMs frequently return a short form like ``agent-335-1-e0e4f``
    (lowercase, trailing digits stripped) while the system stores
    long form like ``Agent-335-1-e0e4f9``. Canonicalize both to the
    same form so a lookup can recover the intended target instead of
    silently dropping the fine-dep.
    """
    import re
    return re.sub(r"\d+$", "", (aid or "").strip()).lower()


# v106 · Fine-dep observability + tiny-agent skip.
# R5 declare_dependencies occasionally logs ``Round 5 dep call
# failed for X: `` with an empty message, losing the root cause.
# Classify the exception and emit a labelled summary instead.

def _fine_dep_exception_summary(exc: BaseException) -> str:
    """Return ``<ClassName: msg-or-empty>`` for logging.

    Anthropic SDK ValidationErrors, asyncio.TimeoutError, and httpx
    close-related exceptions often stringify as empty.  Class name
    is the first diagnostic handle.
    """
    cls = type(exc).__name__
    msg = str(exc)
    if not msg:
        msg = "<empty>"
    return f"<{cls}: {msg[:200]}>"


def _should_skip_fine_dep(
    my_subtasks: list,
    other_agent_ids: list,
) -> bool:
    """True when the R5 fine-dep LLM call is not worth making.

    An agent with fewer than 3 subtasks or no cross-agent peers has
    negligible chance of declaring useful fine deps; skipping spares
    an LLM roundtrip and sidesteps malformed-response paths that
    have historically produced empty-string exceptions.
    """
    if not my_subtasks:
        return True
    if len(my_subtasks) < 3:
        return True
    if not other_agent_ids:
        return True
    return False


# v108 T1 — integration-verify subtask injection.
# Contract drift used to surface only at the R1-end PreCheck, i.e. after
# every code agent had already "finished".  That's too late: by then the
# work is claimed done while the cross-service call chain still 404s.
# Injecting a final subtask per code agent that (a) starts the service
# via svc-start and (b) curls every endpoint in api_spec.json exposes
# the drift inside the agent's own subtask loop, so it shows up as a
# regular subtask failure with a concrete reflection message instead of
# a late-round orchestrator flag.
_INTEGRATION_VERIFY_TEMPLATES: dict[str, str] = {
    "code-frontend": (
        "集成验证（必做，最后一步）:\n"
        "1. svc-start frontend $MY_SERVICE_PORT /workspace/frontend "
        "npm run dev -- --port $MY_SERVICE_PORT --host 0.0.0.0\n"
        "2. 按 api_contracts.json 扫自己要 fetch 的 endpoint:\n"
        "   fail=0\n"
        "   for p in $(jq -r 'if type == \"array\" then .[].path "
        "else (.paths // {}) | keys[] end' "
        "/workspace/shared/contracts/api_spec.json 2>/dev/null); do\n"
        "     rc=$(curl -s -o /dev/null -w '%{http_code}' "
        "http://localhost:$MY_SERVICE_PORT$p)\n"
        "     echo \"$p -> $rc\"\n"
        "     case \"$rc\" in\n"
        "       404) echo "
        "\"ROUTE 404 (add to api_spec.json or fix URL): $p\"; fail=1 ;;\n"
        "       5*)  echo \"5xx HANDLER ERROR: $p\"; fail=1 ;;\n"
        "     esac\n"
        "   done\n"
        "   [ \"$fail\" = 0 ] || { echo \"SELF-VERIFY FAILED\"; exit 1; }\n"
        "3. 读 /workspace/shared/services.json 其他 service 的 port, "
        "curl 对方关键 endpoint\n"
        "4. 任何 404 / 连不上 -> subtask fail 并在 reflection 写原因\n"
    ),
    "code-backend": (
        "集成验证（必做，最后一步）:\n"
        "1. svc-start backend $MY_SERVICE_PORT /workspace/backend "
        "<start_cmd> --port $MY_SERVICE_PORT\n"
        "2. 按 api_contracts.json 扫自己的 route 是否都实现:\n"
        "   fail=0\n"
        "   for p in $(jq -r 'if type == \"array\" then .[].path "
        "else (.paths // {}) | keys[] end' "
        "/workspace/shared/contracts/api_spec.json 2>/dev/null); do\n"
        "     rc=$(curl -s -o /dev/null -w '%{http_code}' "
        "http://localhost:$MY_SERVICE_PORT$p)\n"
        "     echo \"$p -> $rc\"\n"
        "     case \"$rc\" in\n"
        "       404) echo \"ROUTE NOT REGISTERED: $p\"; fail=1 ;;\n"
        "       5*)  echo \"5xx HANDLER ERROR: $p\"; fail=1 ;;\n"
        "     esac\n"
        "   done\n"
        "   [ \"$fail\" = 0 ] || { echo \"SELF-VERIFY FAILED\"; exit 1; }\n"
        "3. 任何 404 / 5xx -> grep app.use / router.get 查路由注册 / "
        "修 handler\n"
    ),
}


def _inject_integration_verify_subtask(
    plan: dict,
    agent_id: str,
) -> dict:
    """Append an integration-verify subtask to a code agent's plan.

    Args:
        plan (``dict``):
            The per-agent plan dict produced in Round 4 of
            ``_run_consensus``.  Must carry a ``template`` key
            (e.g. ``code-frontend``) and a ``subtasks`` list.
        agent_id (``str``):
            The owning agent id — reserved for future per-agent
            customization; currently unused beyond logging.

    Returns:
        ``dict``:
            A shallow-copied plan dict whose ``subtasks`` ends with
            the integration-verify step, or the original ``plan``
            untouched when the template is not a code template or
            the verify step is already present (idempotent).
    """
    if not isinstance(plan, dict):
        return plan
    template = plan.get("template", "")
    if template not in _INTEGRATION_VERIFY_TEMPLATES:
        return plan
    existing = plan.get("subtasks") or []
    if not isinstance(existing, list):
        existing = []
    verify_id = f"integration-verify-{template.replace('code-', '')}"
    if any(
        (s.get("id") if isinstance(s, dict) else "") == verify_id
        for s in existing
    ):
        return plan  # idempotent: already injected
    new_subtasks = list(existing) + [
        {
            "id": verify_id,
            "description": _INTEGRATION_VERIFY_TEMPLATES[template],
        },
    ]
    return {**plan, "subtasks": new_subtasks}


def _grant_repos_for_plan(
    workspace: object,
    agent_id: str,
    estimated_files: list,
) -> None:
    """After R5.5 revises a plan, ensure the agent can push to every
    repo whose files it now touches.

    v108.0 smoke log showed ``agent-335-3-dd324a@localhost not
    authorized for this repo`` — R5.5 reassigned css to the UI
    designer but ``allowed_agents`` was only populated at clone time
    via ``_update_repo_access`` inside ``create_agent_clone``.

    Args:
        workspace (``object``):
            WorkspaceManager instance.  Must expose
            ``grant_repo_access(repo_name, agent_id)``.
        agent_id (``str``):
            Agent to grant push access for.
        estimated_files (``list``):
            Workspace-relative paths from the revised plan.  The first
            path component is treated as the repo name.  Non-string /
            no-slash entries are skipped silently.
    """
    if not estimated_files:
        return
    repos: set[str] = set()
    for path in estimated_files:
        if not isinstance(path, str):
            continue
        normalized = path.strip("/").replace("\\", "/")
        if "/" in normalized:
            repos.add(normalized.split("/", 1)[0])
    for repo in sorted(repos):
        try:
            if not workspace.grant_repo_access(repo, agent_id):
                continue
            logger.info(
                "[R5.5 access] granted %s push to %s",
                agent_id, repo,
            )
        except Exception as exc:
            logger.warning(
                "[R5.5 access] grant failed for %s/%s: %s",
                agent_id, repo, exc,
            )


# v103 #6: ASCII-safe slug for Java/Kotlin package paths.
# v98 saw agent generate com.loan 超市.BackendApplication → mvn fails.
# The Java spec forbids non-ASCII + spaces in package components.
def _ascii_slug(name: str) -> str:
    """Reduce a name to [a-z0-9_-] + short hash for non-ASCII parts.

    Examples:
        'loan-app-backend' -> 'loan-app-backend'   (unchanged)
        'loan app backend' -> 'loan_app_backend'   (space -> _)
        'loan 超市'         -> 'loan_<hash>'        (Chinese -> short hash)
        ''                  -> 'svc'                (empty fallback)
    """
    import hashlib
    import re
    if not name:
        return "svc"
    # Keep ASCII letters, digits, hyphen, underscore.  Convert spaces
    # to underscore.  Non-ASCII runs collapse to a short deterministic
    # hash so different Chinese names don't alias to the same slug.
    ascii_part = re.sub(r"[^\x00-\x7f]+", "__X__", name)
    ascii_part = ascii_part.replace(" ", "_")
    ascii_part = re.sub(r"[^a-zA-Z0-9_\-]", "_", ascii_part)
    if "__X__" in ascii_part:
        digest = hashlib.md5(
            name.encode("utf-8"),
        ).hexdigest()[:6]
        ascii_part = ascii_part.replace("__X__", digest)
    ascii_part = ascii_part.strip("_-") or "svc"
    return ascii_part


def _flatten_consensus_skills(consensus_result: dict) -> dict[str, list[str]]:
    """Return agent_id → skill names derived from consensus.repos[].skills.

    Reads the ``repos`` list that the Manager emits via ``submit_consensus``
    and maps each agent_id that appears in ``repo.agents`` to the skill names
    listed in ``repo.skills``.  An agent that appears in multiple repos
    accumulates skills from all of them.

    If the Manager omitted ``skills`` from a repo (the common case before
    P-G.3 is fully rolled out) the repo is skipped silently.  A non-list
    value for ``skills`` (Manager bug) emits a WARNING and is skipped.

    Args:
        consensus_result (`dict`):
            The full consensus dict as stored in
            ``self.config["_original_consensus"]``.  Expected shape::

                {
                    "consensus": {
                        "repos": [
                            {
                                "name": "backend",
                                "agents": ["agent_1"],
                                "skills": ["django-orm"],   # optional
                            },
                            ...
                        ],
                    },
                }

    Returns:
        `dict[str, list[str]]`:
            Mapping of agent_id to list of skill names.  Returns ``{}``
            when ``consensus_result`` is empty or contains no repos with
            skills.
    """
    by_agent: dict[str, list[str]] = {}
    repos = (consensus_result.get("consensus") or {}).get("repos") or []
    for repo in repos:
        skills = repo.get("skills") or []
        if not isinstance(skills, list):
            logger.warning(
                "[home-prep] consensus.repos[].skills not a list: %r; skipping",
                skills,
            )
            continue
        if not skills:
            continue
        for aid in repo.get("agents", []):
            by_agent.setdefault(aid, []).extend(skills)
    return by_agent


def _merge_skill_install_reports(
    existing: dict | None, new: dict
) -> dict:
    """Merge a second-pass prepare_agent_home report into an existing one.

    List fields are concatenated; int fields are summed; other fields are
    overwritten by the new report.

    Args:
        existing (`dict | None`):
            The baseline report from A-1.6. If None, new report is returned
            as-is.
        new (`dict`):
            The second-pass report (e.g., from B.2-skills dynamic layer).

    Returns:
        `dict`:
            Merged report with lists concatenated, ints summed, and other
            fields overwritten by new values.
    """
    if not existing:
        return new
    merged = dict(existing)
    for k, v in new.items():
        existing_v = merged.get(k)
        if isinstance(v, list) and isinstance(existing_v, list):
            merged[k] = existing_v + v
        elif isinstance(v, int) and isinstance(existing_v, int):
            merged[k] = existing_v + v
        else:
            merged[k] = v
    return merged


def _sanitize_repos_for_java(repos: list[dict]) -> list[dict]:
    """If any repo's framework is Java/Kotlin/SpringBoot, ASCII-slug
    its name so the agent can derive a valid Java package path.

    Non-Java repos (Vite, Express, Django, etc.) are left unchanged.
    Returns a new list; does not mutate input.
    """
    import copy
    JAVA_FRAMEWORKS = (
        "java", "kotlin", "spring", "springboot", "maven", "gradle",
    )
    out = []
    for r in repos:
        fw = str(r.get("framework", "")).lower()
        if any(j in fw for j in JAVA_FRAMEWORKS):
            r2 = copy.deepcopy(r)
            r2["name"] = _ascii_slug(r.get("name", ""))
            out.append(r2)
        else:
            out.append(r)
    return out


# v103 #3: extract {service_name: actual_port} from the structured
# ``self._healthy_services`` list that CollectURLs populates.  Used
# by PreCheck to distinguish "service drifted port" from "service
# genuinely unreachable" so error messages are actionable.  Prefer
# the explicit "port" key; fall back to parsing the URL for legacy
# entries that only carry "url".
def _alive_ports_from_healthy_services(
    healthy: list[dict] | None,
) -> dict[str, int]:
    """Return {service_name: port} from ``self._healthy_services``."""
    out: dict[str, int] = {}
    for svc in healthy or []:
        if not isinstance(svc, dict):
            continue
        name = svc.get("name")
        if not isinstance(name, str) or not name:
            continue
        port = svc.get("port")
        if isinstance(port, int) and port > 0:
            out[name] = port
            continue
        # Legacy fallback: parse port from url "http://host:NNNN[/...]"
        url = svc.get("url")
        if isinstance(url, str):
            import re
            m = re.search(r":(\d+)(?:/|$)", url)
            if m:
                try:
                    out[name] = int(m.group(1))
                except ValueError:
                    pass
    return out


# v104 #7-A: contract drift scanner.  Grep frontend source for
# fetch / axios URL literals and compare against the consensus
# api_contracts list.  Unmatched URLs become 'contract_drift'
# issues surfaced by PreCheck — actionable ("frontend calls X
# but backend doesn't declare it"), not fatal.
_FRONTEND_API_CALL_PATTERN = (
    r"""(?:
        fetch\(\s*['"`](/api/[^'"`?]+)
      | axios\.(?:get|post|put|delete|patch)
        \(\s*['"`](/api/[^'"`?]+)
    )"""
)


def _check_contract_drift(
    repos_dir: str,
    api_contracts: list[dict] | None,
) -> list[dict]:
    """Scan frontend source files under repos_dir for HTTP URL
    literals; return a list of issues for URLs not declared in
    api_contracts.

    Returns [] on missing dirs / empty source / successful match.
    """
    import re
    frontend_dir = os.path.join(repos_dir, "frontend")
    if not os.path.isdir(frontend_dir):
        return []
    pattern = re.compile(_FRONTEND_API_CALL_PATTERN, re.VERBOSE)
    declared: set[str] = {
        c.get("path", "").split("?", 1)[0]
        for c in (api_contracts or [])
        if isinstance(c, dict) and c.get("path")
    }
    seen_urls: set[str] = set()
    for root, _dirs, files in os.walk(frontend_dir):
        if any(p in root for p in ("/node_modules", "/dist", "/build")):
            continue
        for fn in files:
            if not fn.endswith((
                ".ts", ".tsx", ".js", ".jsx", ".vue",
                ".mjs", ".cjs",
            )):
                continue
            fpath = os.path.join(root, fn)
            try:
                with open(fpath, encoding="utf-8", errors="ignore") as f:
                    text = f.read()
            except OSError:
                continue
            for m in pattern.finditer(text):
                url = m.group(1) or m.group(2)
                if url:
                    seen_urls.add(url)
    drift: list[dict] = []
    for url in sorted(seen_urls):
        base = url.split("?", 1)[0]
        if base not in declared:
            _msg = (
                f"frontend calls {url} but not in declared "
                f"api_contracts — add to contract or fix the "
                f"frontend URL"
            )
            drift.append({
                "type": "contract_drift",
                "detail": _msg,
                # Mirror detail into "message" so the shared
                # PreCheck logger (which expects iss["message"])
                # doesn't KeyError on drift entries.
                "message": _msg,
                "owner": "shared_contract",
                # v108 T4: expose the raw URL so the micro-fix
                # patcher can propose api_spec.json entries without
                # re-parsing the message string.
                "url": base,
            })
    return drift


# ── Deterministic port-contract precheck ──────────────────────────
# Empirical root cause (project 729, coffee-shop full-stack): the
# frontend ``vite.config.ts`` proxied ``/api`` to ``localhost:3005``
# while the backend actually listened on 3001 (declared in
# ``services.json`` / ``startup_manifest.json``).  Every API call
# 404'd, and three rounds of LLM cross-diagnosis "found" the cause in
# prose but the fix tasks never prioritised it, so the round never
# converged.  This class of bug has a closed value domain (a port
# number must belong to a declared set) and must be caught by
# deterministic code before acceptance, not left to the LLM.

# Frontend dev-server frameworks / service names — their own listen
# port is NOT a valid proxy *target* (the proxy forwards to a backend).
_FRONTEND_FRAMEWORK_TOKENS = (
    "vite", "react", "vue", "next", "nuxt", "angular", "svelte",
    "solid", "remix", "astro", "webpack", "cra",
)
_FRONTEND_NAME_TOKENS = ("frontend", "front-end", "web", "client", "ui")

# vite.config proxy target: ``target: 'http://localhost:3005'`` (also
# 127.0.0.1, https, and back-tick / double-quote string literals).
_VITE_PROXY_TARGET_PATTERN = re.compile(
    r"""target\s*:\s*['"`]\s*https?://"""
    r"""(?:localhost|127\.0\.0\.1)""" r""":(\d{2,5})""",
    re.IGNORECASE,
)
# package.json CRA-style proxy: ``"proxy": "http://localhost:3005"``.
_PKG_PROXY_TARGET_PATTERN = re.compile(
    r'"proxy"\s*:\s*"\s*https?://'
    r'(?:localhost|127\.0\.0\.1)' r':(\d{2,5})',
    re.IGNORECASE,
)


def _is_frontend_service(name: str, framework: str) -> bool:
    """Return True when a declared service is a frontend dev server.

    A frontend service's own listen port is never a valid proxy
    *target*, so it is excluded from the backend-port set used to
    validate proxy configuration.

    Args:
        name (`str`):
            The service / repo name (e.g. ``"frontend"``).
        framework (`str`):
            The declared framework string (e.g. ``"vite-react"``).

    Returns:
        `bool`:
            True when the service looks like a frontend dev server.
    """
    fw = (framework or "").lower()
    nm = (name or "").lower()
    if any(tok in fw for tok in _FRONTEND_FRAMEWORK_TOKENS):
        return True
    if any(tok in nm for tok in _FRONTEND_NAME_TOKENS):
        return True
    return False


def _collect_declared_backend_ports(
    shared_dir: str | None,
    delivery_dir: str | None,
    consensus: dict | None,
) -> set[int]:
    """Collect declared backend service ports from all authoritative
    sources.

    Merges ports from the consensus ``repos`` list, the shared
    ``services.json`` service map, and every ``startup_manifest.json``
    found under the delivery/shared dirs.  Ports belonging to frontend
    services (see `_is_frontend_service`) are excluded because they are
    never valid proxy targets.

    Args:
        shared_dir (`str | None`):
            Path to ``/workspace/shared`` (holds ``services.json`` and
            legacy ``startup_manifest.json``).
        delivery_dir (`str | None`):
            Path to the delivery workspace root (holds per-repo
            ``startup_manifest.json`` files).
        consensus (`dict | None`):
            The consensus dict; its ``repos`` entries carry
            authoritative ``port`` values.

    Returns:
        `set[int]`:
            The set of declared backend ports (may be empty for pure
            frontend / documentation projects).
    """
    import glob as _glob

    ports: set[int] = set()

    def _add(name: str, framework: str, port: object) -> None:
        if isinstance(port, bool):  # bool is an int subclass — reject
            return
        if isinstance(port, int) and port > 0 and not _is_frontend_service(
            name, framework,
        ):
            ports.add(port)

    # 1. Consensus repos (authoritative — synced into services.json).
    for repo in (consensus or {}).get("repos", []) or []:
        if isinstance(repo, dict):
            _add(
                repo.get("name", ""),
                repo.get("framework", ""),
                repo.get("port", 0),
            )

    # 2. services.json service map: {"services": {name: {port, framework}}}.
    if shared_dir:
        svc_path = os.path.join(shared_dir, "services.json")
        if os.path.isfile(svc_path):
            try:
                with open(svc_path, encoding="utf-8") as f:
                    svc_data = json.load(f)
                services = (svc_data or {}).get("services", {})
                if isinstance(services, dict):
                    for name, meta in services.items():
                        if isinstance(meta, dict):
                            _add(
                                name,
                                meta.get("framework", ""),
                                meta.get("port", 0),
                            )
            except (OSError, ValueError):
                pass

    # 3. startup_manifest.json fragments: {"services": [{name, port}]}.
    manifest_paths: list[str] = []
    if delivery_dir and os.path.isdir(delivery_dir):
        for root, _dirs, files in os.walk(delivery_dir):
            if any(
                p in root
                for p in ("/node_modules", "/dist", "/build", "/.git")
            ):
                continue
            if "startup_manifest.json" in files:
                manifest_paths.append(
                    os.path.join(root, "startup_manifest.json"),
                )
    if shared_dir:
        manifest_paths.extend(
            _glob.glob(os.path.join(shared_dir, "startup_*.json")),
        )
    for mpath in manifest_paths:
        try:
            with open(mpath, encoding="utf-8") as f:
                mdata = json.load(f)
        except (OSError, ValueError):
            continue
        for svc in (mdata or {}).get("services", []) or []:
            if isinstance(svc, dict):
                _add(
                    svc.get("name", ""),
                    svc.get("framework", ""),
                    svc.get("port", 0),
                )

    return ports


def _check_port_contract(
    shared_dir: str | None,
    delivery_dir: str | None,
    consensus: dict | None,
) -> list[dict]:
    """Deterministically verify frontend proxy ports against declared
    backend ports.

    Parses (via regex, without executing JS) every ``vite.config.*``
    and CRA-style ``package.json`` proxy under ``delivery_dir``, and
    flags any proxy target port that is not in the declared backend
    port set.  Pure frontend / documentation projects (no declared
    backend port) and projects with no proxy configuration are skipped
    with zero output.

    Args:
        shared_dir (`str | None`):
            Path to ``/workspace/shared``.
        delivery_dir (`str | None`):
            Path to the delivery workspace root.
        consensus (`dict | None`):
            The consensus dict (its ``repos`` carry declared ports).

    Returns:
        `list[dict]`:
            One structured issue per mismatched proxy, each with keys
            ``type``, ``file`` (delivery-relative path), ``line``
            (matched source line), ``proxy_port``, ``expected_ports``,
            ``expected_port`` (single port when unambiguous, else
            ``None``), and ``message`` (one-line fix instruction).
            Empty when consistent, no backend declared, or no proxy.
    """
    if not delivery_dir or not os.path.isdir(delivery_dir):
        return []

    backend_ports = _collect_declared_backend_ports(
        shared_dir, delivery_dir, consensus,
    )
    if not backend_ports:
        # Pure frontend / doc project — nothing to validate against.
        return []

    sorted_ports = sorted(backend_ports)
    single_port = sorted_ports[0] if len(sorted_ports) == 1 else None

    issues: list[dict] = []
    for root, _dirs, files in os.walk(delivery_dir):
        if any(
            p in root
            for p in ("/node_modules", "/dist", "/build", "/.git")
        ):
            continue
        for fn in files:
            is_vite = fn.startswith("vite.config.") and fn.endswith(
                (".ts", ".js", ".mts", ".cts", ".mjs", ".cjs"),
            )
            is_pkg = fn == "package.json"
            if not (is_vite or is_pkg):
                continue
            fpath = os.path.join(root, fn)
            try:
                with open(fpath, encoding="utf-8", errors="ignore") as f:
                    text = f.read()
            except OSError:
                continue
            pattern = (
                _VITE_PROXY_TARGET_PATTERN if is_vite
                else _PKG_PROXY_TARGET_PATTERN
            )
            rel = os.path.relpath(fpath, delivery_dir)
            for m in pattern.finditer(text):
                try:
                    proxy_port = int(m.group(1))
                except (TypeError, ValueError):
                    continue
                if proxy_port in backend_ports:
                    continue
                # Recover the full source line for the report.
                line_start = text.rfind("\n", 0, m.start()) + 1
                line_end = text.find("\n", m.start())
                if line_end == -1:
                    line_end = len(text)
                line_text = text[line_start:line_end].strip()
                if single_port is not None:
                    fix = (
                        f"{rel} proxy target {proxy_port} 应改为 "
                        f"services.json 声明的 backend 端口 {single_port}"
                    )
                else:
                    fix = (
                        f"{rel} proxy target {proxy_port} 不在已声明的 "
                        f"backend 端口集合 {sorted_ports} 中，请改为其中之一"
                    )
                issues.append({
                    "type": "port_contract_mismatch",
                    "file": rel,
                    "line": line_text,
                    "proxy_port": proxy_port,
                    "expected_ports": sorted_ports,
                    "expected_port": single_port,
                    "message": fix,
                })
    return issues


# v105 P4.12: R5.5 conflict strategy — cowrite vs split.
# Some file conflicts are natural (e.g. App.tsx with multiple
# components added concurrently).  Splitting forces an owner
# decision that makes no sense.  Use file size + conflict
# history to decide.

_COWRITE_SIZE_THRESHOLD = 300  # lines; at/above → split
_COWRITE_FREQ_THRESHOLD = 3    # prev conflicts; at/above → split


def _decide_file_conflict_strategy(
    repo_dir: str,
    file_path: str,
    conflict_count_so_far: int,
) -> str:
    """Return ``"cowrite"`` or ``"split"`` based on file size + history.

    Args:
        repo_dir (`str`):
            Absolute path to the repo root where ``file_path`` lives.
        file_path (`str`):
            Path of the conflicting file relative to ``repo_dir``.
        conflict_count_so_far (`int`):
            Number of prior R5.5 conflicts already observed for this
            file in the current execution (excluding the current one).

    Returns:
        `str`:
            ``"cowrite"`` when agents can safely add to the file
            concurrently, ``"split"`` when Manager must pick a single
            owner.
    """
    import os as _os

    full = _os.path.join(repo_dir, file_path)
    if not _os.path.isfile(full):
        # File doesn't exist yet — cowrite default (they're both
        # creating it; one adds part A, one adds part B)
        return "cowrite"
    try:
        with open(full, encoding="utf-8", errors="ignore") as f:
            line_count = sum(1 for _ in f)
    except OSError:
        return "cowrite"
    if line_count >= _COWRITE_SIZE_THRESHOLD:
        return "split"
    if conflict_count_so_far >= _COWRITE_FREQ_THRESHOLD:
        return "split"
    return "cowrite"


def _reinstall_if_package_json_changed(
    repo_dirs: list[str],
) -> None:
    """v112: revert 后若 package.json / lock file 变了自动 npm ci.

    Checks ``git diff best --name-only`` — comparing current state to the
    best checkpoint we just reverted toward — and runs ``npm ci`` or
    ``pnpm install`` inside each repo where the lockfile diverged.
    Failures are logged but do not abort.
    """
    import subprocess
    for repo_dir in repo_dirs:
        try:
            diff = subprocess.run(
                ["git", "diff", "best", "--name-only"],
                cwd=repo_dir, capture_output=True, text=True, timeout=10,
            )
            changed = set((diff.stdout or "").strip().split("\n"))
        except Exception as e:
            logger.warning(
                "[v112] git diff failed in %s: %s", repo_dir, e,
            )
            continue
        needs_install = any(
            f in changed for f in (
                "package.json", "package-lock.json",
                "pnpm-lock.yaml", "yarn.lock",
            )
        )
        if not needs_install:
            continue
        if os.path.isfile(os.path.join(repo_dir, "pnpm-lock.yaml")):
            cmd = ["pnpm", "install", "--frozen-lockfile"]
        elif os.path.isfile(os.path.join(repo_dir, "package-lock.json")):
            cmd = ["npm", "ci", "--ignore-scripts"]
        else:
            continue
        try:
            result = subprocess.run(
                cmd, cwd=repo_dir, capture_output=True,
                text=True, timeout=180,
            )
            if result.returncode == 0:
                logger.info(
                    "[v112] Reinstalled deps in %s after revert", repo_dir,
                )
            else:
                logger.warning(
                    "[v112] Reinstall non-zero (rc=%d) in %s: %s",
                    result.returncode, repo_dir,
                    (result.stderr or "")[:500],
                )
        except Exception as e:
            logger.warning(
                "[v112] Reinstall failed in %s: %s", repo_dir, e,
            )


def _split_req_by_standards(
    req_id: str, content: str, standards: list,
) -> list[tuple[str, str, str]]:
    """v112: 将一条 req + N 条 delivery_standards 拆成 N 条 sub-req.

    Returns list of (sub_id, sub_content, sub_standard_text) tuples.
    - 若 standards 少于 2 条 → 返回单条 (req_id, content, joined_text)
    - 若 standards >= 2 条 → 拆为 req_id.a / req_id.b / ... 每条带一条
      standard
    - 超过 26 条时退化为 req_id.1 / req_id.2 / ... 数字后缀

    Sub-ids 保留原 req_id 作前缀（便于 fix graph 溯源到 parent req）.
    """
    if not standards:
        return [(req_id, content, "")]
    # Flatten dict entries ({content: ...}) to plain text
    std_texts = [
        s.get("content", "") if isinstance(s, dict) else str(s)
        for s in standards
    ]
    std_texts = [s for s in std_texts if s.strip()]
    if len(std_texts) <= 1:
        joined = "; ".join(std_texts)
        return [(req_id, content, joined)]
    # Multi-standard split
    sep = "."
    out: list[tuple[str, str, str]] = []
    for i, std_text in enumerate(std_texts):
        if i < 26:
            suffix = chr(ord("a") + i)  # a, b, c, ...
        else:
            suffix = str(i - 25)  # 1, 2, ... after z
        sub_id = f"{req_id}{sep}{suffix}"
        out.append((sub_id, content, std_text))
    return out


def _extract_hints_from_action_items(
    regressed_reqs: list[str],
    action_items: dict,
) -> set[str]:
    """Collect affected_files across all action_items whose req is
    in the regressed set.  Returns URL paths + file names.

    v103 #4: replaces regex-over-generic-reason as the primary hint
    source.  Regex fallback over per_req.reason still runs inside
    _revert_regressed_req_files when this returns empty.
    """
    hints: set[str] = set()
    regressed_set = set(regressed_reqs)
    for owner_items in action_items.values():
        if not isinstance(owner_items, list):
            continue
        for item in owner_items:
            if not isinstance(item, dict):
                continue
            if item.get("req") not in regressed_set:
                continue
            for af in item.get("affected_files", []):
                if isinstance(af, str) and af.strip():
                    hints.add(af.strip())
    return hints


def _glob_match_in_workspace(
    workspace_dir: str,
    files_glob: list[str],
    tags: set[str],
) -> list[str]:
    """B+ T6: glob match within workspace for regression fallback.

    Used when git grep finds no tracked files in ``best`` for the
    regression hints — fall back to file pattern matching on the
    current workspace (relative paths returned).

    Args:
        workspace_dir: Absolute path to workspace root.
        files_glob: Glob patterns like ``['frontend/src/pages/Product*.tsx']``.
        tags: Reserved for future use (semantic tag hints), currently unused
              to avoid false positives — see spec design tradeoffs.

    Returns:
        Sorted list of relative paths (relative to ``workspace_dir``).
        Empty if no match, workspace missing, or all patterns rejected.
    """
    import glob as _glob
    if not workspace_dir or not os.path.isdir(workspace_dir):
        return []
    matches: set[str] = set()
    for pattern in files_glob or []:
        # Security: reject path traversal — pattern must not escape
        # workspace_dir even via .. or absolute paths.
        if ".." in pattern or pattern.startswith("/"):
            continue
        full_pattern = os.path.join(workspace_dir, pattern)
        for p in _glob.glob(full_pattern, recursive=True):
            try:
                rel = os.path.relpath(p, workspace_dir)
            except ValueError:
                continue
            if rel.startswith(".."):
                continue
            if os.path.isfile(p):
                matches.add(rel)
    return sorted(matches)


# v103 #2: cross-round tech stack lock.  Prevents Consensus from
# flip-flopping frameworks across rounds (v98 Node→Java; v101
# react→vue3→react).  Lock file lives at
# <shared_dir>/tech_stack.lock and persists for execution lifetime.

_TECH_STACK_LOCK_FILE = "tech_stack.lock"


def _write_tech_stack_lock(
    shared_dir: str | None,
    repos: list[dict],
    round_num: int,
) -> None:
    """Create lock file on first round.  On subsequent rounds, do
    not overwrite frameworks/round_locked — only refresh timestamp.
    """
    import datetime as _dt
    import json as _json
    import os as _os

    if not shared_dir:
        return
    lock_path = _os.path.join(shared_dir, _TECH_STACK_LOCK_FILE)
    frameworks = sorted({
        str(r.get("framework", "")).strip()
        for r in (repos or [])
        if r.get("framework")
    })
    payload = {
        "frameworks": frameworks,
        "round_locked": round_num,
        # Python 3.12: utcnow() is deprecated; use tz-aware now().
        "locked_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
    }
    # First write wins for frameworks + round_locked
    if _os.path.exists(lock_path):
        try:
            with open(lock_path, encoding="utf-8") as f:
                existing = _json.load(f)
            if existing.get("frameworks"):
                payload["frameworks"] = existing["frameworks"]
            if existing.get("round_locked") is not None:
                payload["round_locked"] = existing["round_locked"]
        except (OSError, ValueError):
            pass
    try:
        _os.makedirs(shared_dir, exist_ok=True)
        with open(lock_path, "w", encoding="utf-8") as f:
            _json.dump(payload, f, ensure_ascii=False, indent=2)
    except OSError:
        logger.warning(
            "Failed to write tech_stack.lock at %s", lock_path,
        )


def _read_tech_stack_lock(shared_dir: str | None) -> dict | None:
    """Load tech_stack.lock if present; return None on any error."""
    import json as _json
    import os as _os

    if not shared_dir:
        return None
    lock_path = _os.path.join(shared_dir, _TECH_STACK_LOCK_FILE)
    if not _os.path.exists(lock_path):
        return None
    try:
        with open(lock_path, encoding="utf-8") as f:
            return _json.load(f)
    except (OSError, ValueError):
        return None


def _compose_stack_lock_prompt(shared_dir: str | None) -> str:
    """Return a Chinese string to inject into Consensus prompt if
    a lock exists, empty string otherwise.
    """
    lock = _read_tech_stack_lock(shared_dir)
    if not lock or not lock.get("frameworks"):
        return ""
    fws = ", ".join(lock["frameworks"])
    rnd = lock.get("round_locked", 1)
    return (
        f"【技术栈硬约束 (Round {rnd} 已锁定)】\n"
        f"本项目在 Round {rnd} 的 consensus 已选定技术栈: {fws}\n"
        f"后续所有 round 不得 change frameworks — 修复须在当前栈内进行。\n"
        f"若需要切换栈 (extreme 场景), 必须在 plan 顶层显式给出 "
        f"stack_switch_reason 字段，否则视为违规 plan。\n"
    )


# ─────────────────────────────────────────────────────────────
# P0.2 tech-stack conflict resolver (v101)
#
# When R4.5a rejects a plan 3 times because an agent insists on a
# non-consensus framework (Vue vs React, etc.), we used to
# "proceed with warning" — letting a wrong-stack plan enter
# execution.  Now we rewrite the low-priority agent's plan JSON
# against the high-priority agent's authoritative stack.
#
# Priority source: agent config "role" (code-backend > code-frontend
# > design > qa).  Functionality outranks presentation.
# ─────────────────────────────────────────────────────────────

AGENT_ROLE_PRIORITY: dict[str, int] = {
    "code-backend": 0,
    "code-frontend": 1,
    "design": 2,
    "qa": 3,
    "test": 3,
}

# Language-level stack renames.  Keys are source-token substrings in
# plan JSON (file paths, command args, etc.); values are targets.
# Add sparingly — every entry is a special case that costs review.
STACK_MAPPING: dict[tuple[str, str], dict[str, str]] = {
    ("vue", "react"): {
        ".vue": ".jsx",
        "vue-router": "react-router-dom",
        "vuex": "redux",
        "pinia": "zustand",
        "vue-cli-service": "vite",
        "@vue/cli": "@vitejs/plugin-react",
        "createApp": "createRoot",
    },
    ("react", "vue"): {
        ".jsx": ".vue",
        ".tsx": ".vue",
        "react-router-dom": "vue-router",
        "redux": "vuex",
        "zustand": "pinia",
        "createRoot": "createApp",
    },
}


def _agent_priority(role: str) -> int:
    """Lower number = higher priority.  Unknown roles default to
    the lowest priority (9) so well-known roles always win."""
    return AGENT_ROLE_PRIORITY.get((role or "").lower(), 9)


def _detect_plan_stack(plan: dict) -> str:
    """Infer the framework a plan is written against by looking at
    file extensions and dependency names in its subtasks.  Returns
    a short token like 'vue' / 'react' / '' (unknown)."""
    blob = ""
    for st in (plan.get("subtasks") or []):
        blob += " ".join(st.get("files") or []) + " "
        blob += (st.get("description") or "") + " "
    blob = blob.lower()
    if ".vue" in blob or "vue-router" in blob or "pinia" in blob:
        return "vue"
    if ".jsx" in blob or ".tsx" in blob or "react-router" in blob:
        return "react"
    return ""


def _rewrite_plan_stack(
    plan: dict, from_stack: str, to_stack: str,
) -> dict:
    """Return a new plan with all stack tokens swapped from_stack →
    to_stack.  Only swaps tokens in STACK_MAPPING; untouched tokens
    stay.  Non-destructive: returns a new dict, doesn't mutate
    input."""
    mapping = STACK_MAPPING.get((from_stack, to_stack))
    if not mapping:
        return plan  # no rewrite table available
    import copy
    new_plan = copy.deepcopy(plan)
    for st in (new_plan.get("subtasks") or []):
        # rewrite file list
        new_files = []
        for f in st.get("files", []):
            for src, dst in mapping.items():
                if src in f:
                    f = f.replace(src, dst)
            new_files.append(f)
        st["files"] = new_files
        # rewrite description (best-effort; agent will see the diff
        # in next prompt and can fill real implementation details)
        desc = st.get("description", "")
        for src, dst in mapping.items():
            desc = desc.replace(src, dst)
        st["description"] = desc
    return new_plan


def _resolve_stack_conflict(
    plans: dict[str, dict],
    agent_configs: list[dict],
) -> tuple[dict[str, dict], list[str]]:
    """Detect and resolve tech-stack conflict across a set of plans.

    Returns (possibly-rewritten plans dict, list of override logs).
    Empty log list = no conflict / no rewrite needed.
    """
    # 1. Build agent_id → role → priority map
    role_map = {c["agent_id"]: c.get("role", "") for c in agent_configs}
    pri_map = {aid: _agent_priority(r) for aid, r in role_map.items()}

    # 2. Infer each plan's stack
    stacks = {aid: _detect_plan_stack(p) for aid, p in plans.items()}
    non_empty = {aid: s for aid, s in stacks.items() if s}
    if len(set(non_empty.values())) <= 1:
        return plans, []  # zero or one stack in use — no conflict

    # 3. Pick authoritative stack: highest-priority agent wins
    authoritative_aid = min(non_empty, key=lambda a: pri_map.get(a, 9))
    authoritative_stack = non_empty[authoritative_aid]

    # 4. Rewrite lower-priority agents' plans
    logs: list[str] = []
    out = dict(plans)
    for aid, stack in non_empty.items():
        if stack == authoritative_stack:
            continue
        out[aid] = _rewrite_plan_stack(
            plans[aid], stack, authoritative_stack,
        )
        logs.append(
            f"Tech stack override: {aid} plan rewritten "
            f"{stack} → {authoritative_stack} "
            f"(authority: {authoritative_aid} role="
            f"{role_map.get(authoritative_aid, '?')})"
        )
    return out, logs


def _infer_repo_category(repo: dict) -> str:
    """Infer a repo's deployable category from its name/framework.

    Returns the matching template id (e.g. ``code-frontend``) if a
    keyword match is found, else empty string.
    """
    haystack = " ".join(
        str(repo.get(k, "")) for k in ("name", "framework", "type")
    ).lower()
    for category, keywords in _REPO_CATEGORY_KEYWORDS.items():
        if any(kw in haystack for kw in keywords):
            return category
    return ""


# Non-deployable templates — which deployable repo do they attach to?
# Value "__all__" = cross-cutting concern (attach to every deployable
# repo).  Value None = does not attach to any repo (writes to
# /workspace/shared/ or has no code output).  Missing key = attach to
# first deployable repo as fallback.
_NON_DEPLOYABLE_ATTACH: dict[str, str | None] = {
    "design": "code-frontend",
    "ux": "code-frontend",
    "research": None,
    "product": None,
    "qa": "__all__",
}

# Default ports per deployable template for initial services.json.
# Manager/agents may override via contracts, but this gives a stable
# starting value so Supervisor/acceptance can probe known addresses.
_DEFAULT_PORT_BY_TEMPLATE: dict[str, int] = {
    "code-frontend": 5173,
    "code-backend": 8000,
    "code-mobile": 8081,
    "code-cli": 0,
    "code-data": 8100,
    "code-infra": 0,
}

# Human-readable repo names per template.
_REPO_NAME_BY_TEMPLATE: dict[str, str] = {
    "code-frontend": "frontend",
    "code-backend": "backend",
    "code-mobile": "mobile",
    "code-cli": "cli",
    "code-data": "data",
    "code-infra": "infra",
}

# v115-1a: B3 port mapping — role-primary + instance-suffix
# Safety group only needs 3000-3099 range open.
_V115_ROLE_PORT_BASE: dict[str, int] = {
    "frontend": 3000,
    "backend":  3001,
    "admin":    3002,
    "ui":       3003,
    "api":      3004,
}
_V115_DEFAULT_ROLE_PORT = 3009  # unknown roles


def _v115_normalize_service_ports(services: dict) -> None:
    """Rewrite services dict port fields to B3 pattern in-place.

    For each service, compute port = base + instance_idx * 10 where
    base comes from role (from ``service["role"]`` or service key
    itself), and instance_idx is 0, 1, 2... for Nth service sharing
    the same role.

    Args:
        services (`dict`):
            Dict keyed by service_name → {port, role?, agents}.
            Mutated in place.
    """
    role_counts: dict[str, int] = {}
    for svc_name, svc in list(services.items()):
        if not isinstance(svc, dict):
            continue
        role = svc.get("role") or svc_name.split("-")[0]
        role = str(role).lower()
        base = _V115_ROLE_PORT_BASE.get(role, _V115_DEFAULT_ROLE_PORT)
        instance_idx = role_counts.get(role, 0)
        role_counts[role] = instance_idx + 1
        new_port = base + instance_idx * 10
        old_port = svc.get("port")
        if old_port != new_port:
            logger.warning(
                "[v115-1a] rewrote %s port %s → %d (role=%s instance=%d)",
                svc_name, old_port, new_port, role, instance_idx,
            )
            svc["port"] = new_port


def _auto_partition_repos(unique_agents: list[dict]) -> list[dict]:
    """Deterministically partition agents into repos by template.

    One repo per distinct deployable template category; non-deployable
    agents attach to their natural home per ``_NON_DEPLOYABLE_ATTACH``.
    Returns list of dicts with ``name/framework/port/agents/
    scaffold_agent`` — framework is left empty for Manager to fill.

    Args:
        unique_agents: list of {"agent_id", "template", ...}

    Returns:
        list of repo dicts; empty when team has no deployable agents.
    """
    by_template: dict[str, list[str]] = {}
    for a in unique_agents:
        t = a.get("template", "")
        if t:
            by_template.setdefault(t, []).append(a["agent_id"])

    deployable = {
        t: aids for t, aids in by_template.items()
        if t in _DEPLOYABLE_TEMPLATES
    }
    non_deployable = {
        t: aids for t, aids in by_template.items()
        if t not in _DEPLOYABLE_TEMPLATES
    }

    if not deployable:
        return []

    # Collect cross-cutting agents (qa, etc.)
    cross_cutting: list[str] = []
    for nd_tmpl, nd_aids in non_deployable.items():
        if _NON_DEPLOYABLE_ATTACH.get(nd_tmpl) == "__all__":
            cross_cutting.extend(nd_aids)

    # Default-home fallback: if a non-deployable template has no
    # configured home, attach to the first deployable category.
    first_deployable_tmpl = sorted(deployable.keys())[0]

    repos: list[dict] = []
    for dep_tmpl in sorted(deployable.keys()):
        dep_aids = deployable[dep_tmpl]
        agents = list(dep_aids)
        for nd_tmpl, nd_aids in non_deployable.items():
            home = _NON_DEPLOYABLE_ATTACH.get(
                nd_tmpl, first_deployable_tmpl,
            )
            if home is None or home == "__all__":
                continue
            if home == dep_tmpl:
                agents.extend(nd_aids)
        agents.extend(cross_cutting)

        repos.append({
            "name": _REPO_NAME_BY_TEMPLATE.get(dep_tmpl, dep_tmpl),
            "framework": "",
            "port": _DEFAULT_PORT_BY_TEMPLATE.get(dep_tmpl, 0),
            "agents": agents,
            "scaffold_agent": dep_aids[0],
        })
    return repos


# -----------------------------------------------------------------------
# Channel helper (no Django dependency — works inside containers)
# -----------------------------------------------------------------------

def _make_channel(namespace: str, *parts: str) -> str:
    """Build a Centrifugo channel name.

    Reads ``CENTRIFUGO_CHANNEL_PREFIX`` from env (set by container config).
    Falls back to Django settings if available (server-side usage).
    """
    prefix = os.environ.get("CENTRIFUGO_CHANNEL_PREFIX", "")
    if not prefix:
        try:
            from django.conf import settings
            prefix = getattr(settings, "CENTRIFUGO_CHANNEL_PREFIX", "")
        except Exception:
            pass
    suffix = ":".join(parts)
    return f"{prefix}{namespace}:{suffix}"


# -----------------------------------------------------------------------
# Lightweight storage helper (S3 or OSS based on CLOUD_PROVIDER)
# -----------------------------------------------------------------------

def _upload_bytes(key: str, data: bytes, content_type: str = "") -> bool:
    """Upload bytes to S3 or OSS depending on CLOUD_PROVIDER env."""
    provider = os.environ.get("CLOUD_PROVIDER", "aws")
    bucket = os.environ.get("S3_BUCKET") or os.environ.get("OSS_BUCKET_NAME", "")

    if provider == "aliyun":
        try:
            import oss2
            ak = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_ID", "")
            sk = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_SECRET", "")
            endpoint = os.environ.get("OSS_ENDPOINT", "https://oss-cn-hangzhou.aliyuncs.com")
            auth = oss2.Auth(ak, sk)
            bucket_obj = oss2.Bucket(auth, endpoint, bucket)
            headers = {}
            if content_type:
                headers["Content-Type"] = content_type
            bucket_obj.put_object(key, data, headers=headers or None)
            return True
        except Exception as exc:
            logger.warning("OSS upload failed for %s: %s", key[:80], exc)
            return False
    else:
        try:
            import boto3
            s3 = boto3.client("s3")
            extra = {}
            if content_type:
                extra["ContentType"] = content_type
            s3.put_object(Bucket=bucket, Key=key, Body=data, **extra)
            return True
        except Exception as exc:
            logger.warning("S3 upload failed for %s: %s", key[:80], exc)
            return False


# -----------------------------------------------------------------------
# Lightweight SSE publisher (no Django dependency)
# -----------------------------------------------------------------------

class ContainerSSEBridge:
    """Publish SSE events directly to Redis from inside the container.

    Fully compatible with the frontend event format used by
    ``observability.pubsub.publish_event`` and the EC2-side ``SSEBridge``.

    Features:
    - Publishes to Redis pub/sub channels (``sse:{tenant}`` + ``execution:{round}``)
    - Appends to Redis history LIST (``stream_events:{round}``) for reconnection replay
    - Optionally dual-writes to Centrifugo (if ``CENTRIFUGO_URL`` is set)
    - Same method signatures as ``orchestration.sse_bridge.SSEBridge``

    Args:
        execution_round_id: UUID string of the execution round.
        tenant_id: UUID string of the tenant.
        project_id: Optional project ID string.
        redis_url: Redis connection URL.
    """

    # TTL for history list (2 hours)
    _HISTORY_TTL = 7200

    def __init__(
        self,
        execution_round_id: str,
        tenant_id: str,
        project_id: str = "",
        redis_url: str = "",
    ) -> None:
        self.execution_round_id = execution_round_id
        self.tenant_id = tenant_id
        self.project_id = project_id
        self._redis_url = redis_url
        self._redis = None
        self._centrifugo = None
        self._centrifugo_checked = False
        self._started_agents: set[str] = set()
        self._completed_nodes = 0
        self._total_nodes = 0
        self._role_name_map: dict[str, str] = {}

        # ── Observability: local JSONL persistence ──
        self._jsonl_path = "/workspace/observability.jsonl"
        self._jsonl_file = None
        try:
            self._jsonl_file = open(  # noqa: SIM115
                self._jsonl_path, "a", encoding="utf-8",
            )
        except Exception as exc:
            logger.warning("Cannot open observability JSONL: %s", exc)

    def set_agent_names(self, mapping: dict[str, str]) -> None:
        """Register a role → display-name mapping.

        Once set, all SSE events will use the display name instead of
        the raw role string for ``agent_name``.

        Args:
            mapping: Dict of role (e.g. "backend") to display name
                (e.g. "Astra").
        """
        self._role_name_map.update(mapping)

    def _resolve_name(self, agent_role: str) -> str:
        """Translate agent role to display name if mapping exists."""
        return self._role_name_map.get(agent_role, agent_role)

    def _get_redis(self):
        """Lazy Redis client."""
        if self._redis is None and self._redis_url:
            try:
                import redis
                self._redis = redis.from_url(self._redis_url)
            except Exception as exc:
                logger.warning("Redis unavailable: %s", exc)
        return self._redis

    def _get_centrifugo(self):
        """Lazy Centrifugo HTTP client (optional)."""
        if self._centrifugo_checked:
            return self._centrifugo
        self._centrifugo_checked = True

        url = os.environ.get("CENTRIFUGO_URL", "")
        api_key = os.environ.get("CENTRIFUGO_API_KEY", "")
        if not url or not api_key:
            return None
        try:
            import httpx
            self._centrifugo = {
                "url": url.rstrip("/") + "/api/publish",
                "key": api_key,
                "client": httpx.Client(timeout=5),
            }
        except Exception as exc:
            logger.debug("Centrifugo client init failed: %s", exc)
        return self._centrifugo

    # Event types that are too noisy for the replay history list.
    # They are still published via pub/sub for real-time display.
    _HISTORY_SKIP_TYPES = frozenset({
        "agent_thinking",
        "agent_thinking_delta",
        "tool_called",         # High-volume, not needed for state recovery
        "collaboration_message",
    })
    _HISTORY_MAX = 2000  # Increased from 500 to retain topology_init

    # Event types to skip when persisting to local JSONL.
    # These are either too noisy or already captured elsewhere.
    _PERSIST_SKIP_TYPES = frozenset({
        "agent_thinking_delta",  # Streaming fragments, high volume
        "filetree_updated",      # File tree diffs
        "artifact_created",      # Already in ExecutionArtifact table
        "topology_init",         # Topology state snapshots
        "topology_update",       # Topology incremental updates
    })

    def _publish(self, event_type: str, data: dict) -> None:
        """Publish an event to Redis channels + history list + Centrifugo."""
        message = {
            "type": event_type,
            "data": data,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "execution_round_id": self.execution_round_id,
        }
        if self.project_id:
            message["project_id"] = self.project_id

        # 1. Redis pub/sub + history (best-effort)
        client = self._get_redis()
        if client:
            try:
                payload = json.dumps(message)

                client.publish(_make_channel("sse", self.tenant_id), payload)
                client.publish(
                    _make_channel("execution", self.execution_round_id), payload
                )

                # History list for reconnection replay.
                # Skip high-frequency events that would push out structural
                # events (topology_init, topology_update, execution_*).
                # Determine whether to write this event to the reconnection history list.
                # Acceptance-stage thinking_delta / tool_called are normally high-volume
                # and skipped, but the AcceptanceDrawer UI needs backfill to recover state
                # after a page refresh — so we special-case node_id == 'accept-main'.
                if event_type not in self._HISTORY_SKIP_TYPES:
                    write_history = True
                elif message["data"].get("node_id") == "accept-main":
                    write_history = True
                else:
                    write_history = False

                if write_history:
                    history_key = f"stream_events:{self.execution_round_id}"
                    pipe = client.pipeline(transaction=False)
                    pipe.rpush(history_key, payload)
                    pipe.ltrim(history_key, -self._HISTORY_MAX, -1)
                    pipe.expire(history_key, self._HISTORY_TTL)
                    pipe.execute()
            except Exception as exc:
                logger.warning("Redis publish failed: %s", exc)

        # 2. Centrifugo (best-effort, independent of Redis)
        try:
            cfg = self._get_centrifugo()
            if cfg:
                centrifugo_data = {"type": event_type, **data}
                cfg["client"].post(
                    cfg["url"],
                    json={
                        "channel": _make_channel("execution", self.execution_round_id),
                        "data": centrifugo_data,
                    },
                    headers={"Authorization": f"apikey {cfg['key']}"},
                )
        except Exception:
            pass  # fire-and-forget

        # 3. Local JSONL persistence (best-effort)
        if self._jsonl_file and event_type not in self._PERSIST_SKIP_TYPES:
            try:
                self._jsonl_file.write(json.dumps(message, default=str))
                self._jsonl_file.write("\n")
                self._jsonl_file.flush()
            except Exception as exc:
                logger.debug("JSONL write failed: %s", exc)

    def close_jsonl(self) -> None:
        """Flush and close the observability JSONL file."""
        if self._jsonl_file:
            try:
                self._jsonl_file.flush()
                self._jsonl_file.close()
            except Exception:
                pass
            self._jsonl_file = None

    # -- High-level event methods (same interface as SSEBridge) --

    def on_progress(
        self,
        phase: str = "",
        *,
        current_agent: str = "",
        progress_percent: int = 0,
        completed_tasks: int = 0,
        total_tasks: int = 0,
        message: str = "",
        **kwargs: Any,
    ) -> None:
        """Emit a progress event.

        Signature matches ``SSEBridge.on_progress()``.

        Also schedules a dual-write so ``ExecutionProgress.current_phase``
        in the backend DB tracks the latest ``phase``. Consumers that
        refresh the round detail after the SSE buffer expires (page
        reload, V2 RoundTable initial paint) get the right stage label
        without depending on the transient Centrifugo stream.
        """
        self._publish("execution_progress", {
            "execution_round_id": self.execution_round_id,
            "status": "running",
            "phase": phase,
            "current_agent": current_agent,
            "progress_percent": progress_percent,
            "completed_tasks": completed_tasks,
            "total_tasks": total_tasks,
            "message": message,
            **kwargs,
        })
        # Persist phase + summary so REST consumers see the latest stage
        # even before the next SSE event arrives. Only meaningful when
        # the caller supplied a phase tag.
        #
        # ``usage_update`` is a piggyback signal emitted on every LLM
        # response to refresh cumulative token/cost counters — it is
        # NOT a stage transition. Writing it to ``current_phase`` clobbers
        # the real stage (consensus_r* / executing / ...) and breaks the
        # V2 RoundTable 5-stage indicator. Skip the dual-write for it.
        if phase and phase != "usage_update":
            try:
                self._schedule_topology_dual_write(
                    "execution_progress",
                    {
                        "phase": phase,
                        "current_agent": current_agent,
                        "current_task": message[:255] if message else "",
                        "progress_percent": progress_percent,
                        # ``_current_round`` is maintained by
                        # ``_execute_single_round`` / ``_execute_fix_round``
                        # at every outer iteration. Pass it along so the
                        # backend can write ``ExecutionProgress.current_inner_round``,
                        # which the V2 RoundTable sidebar uses to highlight
                        # the latest round.
                        "inner_round_number": getattr(
                            self, "_current_round", 1,
                        ),
                    },
                )
            except Exception:
                logger.debug(
                    "Failed to schedule execution_progress dual-write",
                    exc_info=True,
                )

    def on_agent_status(
        self,
        node_id: str,
        agent_role: str,
        state: str,
        message: str = "",
        phase: str = "",
        inner_round: int = 0,
    ) -> None:
        """Emit agent status event.

        Maps A2A TaskState values to frontend-compatible event types.

        Args:
            node_id (`str`):
                The graph node ID for this agent.
            agent_role (`str`):
                The agent role name.
            state (`str`):
                Task state: "working", "completed", or "failed".
            message (`str`, optional):
                Status message, may carry typed prefixes such as
                ``[role] [thinking]…`` or ``[role] [tool_call]…``.
            phase (`str`, optional):
                Acceptance phase tag (e.g. ``"acceptance_code"``).
            inner_round (`int`, optional):
                Inner round number within the acceptance phase.
        """
        resolved = self._resolve_name(agent_role)

        if state == "working" and agent_role not in self._started_agents:
            self._started_agents.add(agent_role)
            self._publish("agent_started", {
                "execution_round_id": self.execution_round_id,
                "agent_name": resolved,
                "node_id": node_id,
                "task": message[:500] if message else "",
                "phase": phase,
                "inner_round_number": inner_round,
            })

        if state == "working" and message:
            # Parse typed message prefixes from executor:
            #   [role] [thinking]text  → thinking delta (stream append)
            #   [role] [tool_call]name|desc → tool call event
            #   [role] [tool_result]ok/x → tool result event
            # Strip the "[role] " prefix first — it's already in agent_role.
            body = message
            prefix_end = body.find("] ")
            if body.startswith("[") and prefix_end != -1:
                body = body[prefix_end + 2:]

            if body.startswith("[thinking]"):
                delta = body[len("[thinking]"):]
                self._publish("agent_thinking_delta", {
                    "execution_round_id": self.execution_round_id,
                    "agent_name": resolved,
                    "delta": delta[:2000],
                    "node_id": node_id,
                    "phase": phase,
                    "inner_round_number": inner_round,
                })
            elif body.startswith("[tool_call]"):
                payload = body[len("[tool_call]"):]
                tool_name, _, tool_desc = payload.partition("|")
                self._publish("tool_called", {
                    "execution_round_id": self.execution_round_id,
                    "tool_name": tool_name,
                    "agent_name": resolved,
                    "description": tool_desc[:500],
                    "subtype": "tool_call",
                    "success": True,
                    "node_id": node_id,
                    "phase": phase,
                    "inner_round_number": inner_round,
                })
            elif body.startswith("[tool_result]"):
                marker = body[len("[tool_result]"):]
                self._publish("tool_called", {
                    "execution_round_id": self.execution_round_id,
                    "tool_name": "",
                    "agent_name": resolved,
                    "description": f"Result: {marker}",
                    "subtype": "tool_result",
                    "success": marker != "x",
                    "node_id": node_id,
                    "phase": phase,
                    "inner_round_number": inner_round,
                })
            else:
                # Untyped working message (e.g. "Starting...", board status)
                self._publish("agent_thinking", {
                    "execution_round_id": self.execution_round_id,
                    "agent_name": resolved,
                    "thinking_content": message[:2000],
                    "thinking_type": "reasoning",
                    "node_id": node_id,
                    "phase": phase,
                    "inner_round_number": inner_round,
                })
        elif state == "completed":
            self._publish("agent_completed", {
                "execution_round_id": self.execution_round_id,
                "agent_name": resolved,
                "node_id": node_id,
                "output": message[:500],
                "phase": phase,
                "inner_round_number": inner_round,
            })
        elif state == "failed":
            # Sidecars emit state=failed with an EMPTY message on transient
            # conditions (stream reconnects, poll races) — round 0a140b0d
            # logged 49 such events in one run, flipping agent cards into a
            # messageless error state in the 会议室/办公室 views. Only a
            # failed state that carries an actual error message is worth
            # surfacing to the UI.
            if not (message or "").strip():
                logger.debug(
                    "[agent_error] suppressed empty failed-state event "
                    "(agent=%s node=%s)", resolved, node_id,
                )
                return
            # Use "agent_error" to match frontend expectation (not "agent_failed")
            self._publish("agent_error", {
                "execution_round_id": self.execution_round_id,
                "agent_name": resolved,
                "node_id": node_id,
                "error": message[:500],
                "phase": phase,
                "inner_round_number": inner_round,
            })

    def on_agent_artifact(
        self,
        node_id: str,
        agent_role: str,
        data: dict,
    ) -> None:
        """Emit agent artifact event with backward-compatible artifact_created."""
        resolved = self._resolve_name(agent_role)
        files = data.get("files", [])
        file_paths = [
            f.get("path", "") if isinstance(f, dict) else str(f)
            for f in files[:50]
        ]

        # New A2A-style event
        self._publish("agent_artifact", {
            "execution_round_id": self.execution_round_id,
            "agent_name": resolved,
            "node_id": node_id,
            "files": file_paths,
            "file_count": len(files),
            "success": data.get("success", False),
            "elapsed_seconds": data.get("elapsed_seconds", 0),
        })

        # Backward-compatible artifact_created per file
        for fpath in file_paths[:20]:
            self._publish("artifact_created", {
                "execution_round_id": self.execution_round_id,
                "fileName": fpath.split("/")[-1] if fpath else "",
                "filePath": fpath,
                "language": _guess_language(fpath),
                "sizeBytes": 0,
                "agent_name": resolved,
                "node_id": node_id,
            })

        # Notify frontend of filetree changes
        if file_paths:
            self.on_filetree_updated(
                new_files=file_paths,
                agent_name=resolved,
            )

    def on_tool_event(
        self,
        node_id: str,
        agent_role: str,
        tool_name: str,
        desc: str,
        *,
        subtype: str = "tool_call",
        success: bool = True,
        phase: str = "",
        inner_round: int = 0,
    ) -> None:
        """Emit a tool_called event.

        Matches ``SSEBridge.on_tool_event()`` signature.

        Args:
            node_id (`str`):
                The graph node ID for this agent.
            agent_role (`str`):
                The agent role name.
            tool_name (`str`):
                Name of the tool being called or returning a result.
            desc (`str`):
                Human-readable description of the tool invocation.
            subtype (`str`, optional):
                Event subtype: ``"tool_call"`` or ``"tool_result"``.
            success (`bool`, optional):
                Whether the tool call succeeded.
            phase (`str`, optional):
                Acceptance phase tag (e.g. ``"acceptance_ux"``).
            inner_round (`int`, optional):
                Inner round number within the acceptance phase.
        """
        self._publish("tool_called", {
            "execution_round_id": self.execution_round_id,
            "tool_name": tool_name,
            "agent_name": self._resolve_name(agent_role),
            "description": desc,
            "subtype": subtype,
            "success": success,
            "node_id": node_id,
            "phase": phase,
            "inner_round_number": inner_round,
        })

    def on_topology_init(
        self, graph_data: dict, agent_map: dict,
        completed_nodes: set[str] | None = None,
        round_number: int = 1,
        max_rounds: int = 99,
        stage_status: dict[str, str] | None = None,
        requirements_data: list[dict] | None = None,
        passed_node_ids: list[str] | None = None,
    ) -> None:
        """Emit topology_init with full 5-stage pipeline.

        Builds env → plan → exec → accept → deliver pipeline.
        The ``exec`` stage is populated from ``graph_data``; the other
        four stages use fixed placeholder nodes whose status is set
        via ``stage_status``.

        Args:
            graph_data: Task graph with nodes and node_dependencies.
            agent_map: Mapping of agent_id to role name.
            completed_nodes: Set of node IDs already completed (preserved
                on re-init after graph expansion).
            round_number: Current execution round (1-based).
            max_rounds: Maximum number of retry rounds.
            stage_status: Maps fixed node IDs (env-init, plan-main,
                accept-main, deliver-main) to status strings.
            requirements_data: Original project requirements from API.
                Each dict has id, content, type, delivery_standards.
        """
        done = completed_nodes or set()
        ss = stage_status or {}
        nodes = graph_data.get("nodes", [])
        dep_map = graph_data.get("node_dependencies", {})

        # --- Build exec stage nodes ---
        exec_nodes: list[dict[str, Any]] = []
        exec_node_ids: set[str] = set()
        for node in nodes:
            nid = node.get("node_id", "")
            exec_node_ids.add(nid)
            req = node.get("requirement", "")
            if isinstance(req, dict):
                label = req.get("notes", "") or req.get("content", str(req))
            else:
                label = str(req) if req else nid
            if len(label) > 80:
                label = label[:77] + "..."

            agent_ids = node.get("assigned_agent_ids", [])
            agent_id = agent_ids[0] if agent_ids else ""
            meta = node.get("metadata") or {}
            agent_name = (
                node.get("agent_name")
                or meta.get("agent_name")
                or agent_map.get(agent_id, "")
                or agent_id
                or meta.get("role")
                or meta.get("agent_role")
                or nid
            )
            parent_reqs_raw = meta.get("parent_reqs", "")
            parent_reqs = (
                [r.strip() for r in parent_reqs_raw.split(",") if r.strip()]
                if parent_reqs_raw else []
            )

            entry: dict[str, Any] = {
                "id": nid,
                "label": label,
                "status": "completed" if nid in done else "waiting",
                "type": "task",
                "agent_name": agent_name,
            }
            if parent_reqs:
                entry["parent_reqs"] = parent_reqs
            exec_nodes.append(entry)

        # --- Exec-internal edges ---
        edges: list[dict[str, str]] = []
        for nid, deps in dep_map.items():
            for dep in (deps if isinstance(deps, (list, set)) else []):
                edges.append({"from": dep, "to": nid})

        # --- Root / leaf exec nodes for inter-stage wiring ---
        depended_on: set[str] = set()
        root_exec: list[str] = []
        for nid in exec_node_ids:
            raw_deps = dep_map.get(nid, [])
            has_exec_dep = False
            for d in (raw_deps if isinstance(raw_deps, (list, set)) else []):
                if d in exec_node_ids:
                    depended_on.add(d)
                    has_exec_dep = True
            if not has_exec_dep:
                root_exec.append(nid)
        leaf_exec = [n for n in exec_node_ids if n not in depended_on]

        # --- Inter-stage edges ---
        edges.append({"from": "env-init", "to": "plan-main"})
        for r in root_exec:
            edges.append({"from": "plan-main", "to": r})
        for lf in leaf_exec:
            edges.append({"from": lf, "to": "accept-main"})
        edges.append({"from": "accept-main", "to": "deliver-main"})

        # --- Full 5-stage pipeline ---
        pipeline = [
            {
                "id": "env", "label": "环境初始化",
                "nodes": [{"id": "env-init", "label": "工作空间初始化",
                           "status": ss.get("env-init", "waiting")}],
            },
            {
                "id": "plan", "label": "需求规划",
                "nodes": [{"id": "plan-main", "label": "任务图构建",
                           "status": ss.get("plan-main", "waiting")}],
            },
            {"id": "exec", "label": "任务执行", "nodes": exec_nodes},
            {
                "id": "accept", "label": "验收",
                "nodes": [{"id": "accept-main", "label": "合并与验收",
                           "status": ss.get("accept-main", "waiting")}],
            },
            {
                "id": "deliver", "label": "交付",
                "nodes": [{"id": "deliver-main", "label": "打包与上传",
                           "status": ss.get("deliver-main", "waiting")}],
            },
        ]

        # --- Requirement (project-level) nodes for bipartite graph ---
        # In fix rounds (Round 2+), passed_node_ids indicates which
        # requirements already passed.  Active (fix) requirements use
        # the rewritten description from graph_data.
        passed_set = set(passed_node_ids or [])
        active_nids = {
            n.get("node_id", "") for n in nodes
            if not (n.get("metadata", {}) or {}).get("is_scaffold")
        }
        # Quick lookup: node_id → graph node (for fix descriptions)
        graph_node_map = {
            n.get("node_id", ""): n for n in nodes
        }

        # v112 C3: sub-id 拆分后聚合到 parent req 节点
        # (passed/active/done 用 sub-id，parent node 状态从 sub-ids 聚合)
        all_node_ids = passed_set | active_nids | set(done)
        req_nodes: list[dict[str, Any]] = []
        if requirements_data:
            for req in requirements_data:
                if req.get("type") != "requirement":
                    continue
                parent_rid = f"req-{req['id']}"
                label = req.get("content", "")

                # Collect any sub-ids (req-X and req-X.a / req-X.1 / ...)
                sub_ids = [
                    nid for nid in all_node_ids
                    if nid == parent_rid
                    or nid.startswith(parent_rid + ".")
                ]
                if not sub_ids:
                    sub_ids = [parent_rid]

                # Aggregate status across sub-ids
                if all(sid in passed_set for sid in sub_ids):
                    status = "completed"
                elif any(sid in active_nids for sid in sub_ids):
                    # Active this round — use fix description if available
                    for sid in sub_ids:
                        gn = graph_node_map.get(sid)
                        if gn:
                            fix_req = gn.get("requirement", "")
                            if (
                                isinstance(fix_req, str)
                                and "[修复]" in fix_req
                            ):
                                # Show first line of fix instruction
                                label = fix_req.split("\n")[0]
                                break
                    if all(sid in done for sid in sub_ids):
                        status = "completed"
                    else:
                        status = "waiting"
                else:
                    status = "waiting"

                if len(label) > 60:
                    label = label[:57] + "..."
                req_nodes.append({
                    "id": parent_rid,
                    "label": label,
                    "status": status,
                })

        # Req → subtask edges (many-to-many from parent_reqs)
        for en in exec_nodes:
            for rid in en.get("parent_reqs", []):
                edges.append({"from": rid, "to": en["id"]})

        # --- Progress (exec nodes + 4 fixed nodes) ---
        fixed_done = sum(1 for v in ss.values() if v == "completed")
        self._total_nodes = len(exec_nodes) + 4
        self._completed_nodes = len(done) + fixed_done

        topology_payload = {
            "execution_round_id": self.execution_round_id,
            "round_number": round_number,
            "max_rounds": max_rounds,
            "status": "running",
            "pipeline": pipeline,
            "requirements": req_nodes,
            "edges": edges,
            "retry_edge": {
                "from": "accept-main",
                "to": root_exec[0] if root_exec else "scaffold",
                "label": "重试",
            },
            "progress": {
                "completed_nodes": self._completed_nodes,
                "total_nodes": self._total_nodes,
                "percent": (
                    int(self._completed_nodes / self._total_nodes * 100)
                    if self._total_nodes else 0
                ),
            },
        }
        self._publish("topology_init", topology_payload)
        # Dual-write to backend so ``ExecutionTopologyView`` can serve
        # this snapshot to consumers that didn't get the SSE event
        # (post-round REST reads, replay after page refresh).
        # ContainerOrchestrator runs in its own process, so we schedule
        # the async ingest as a fire-and-forget task.
        try:
            self._schedule_topology_dual_write(
                "topology_init",
                {"snapshot": topology_payload},
            )
        except Exception:
            logger.warning(
                "Failed to schedule topology_init dual-write",
                exc_info=True,
            )

    def on_topology_update(
        self, node_id: str, status: str, **kwargs: Any,
    ) -> None:
        """Emit topology_update with updates array + progress.

        Matches ``SSEBridge.on_topology_update()`` format expected by frontend.
        """
        if status in ("completed", "failed"):
            self._completed_nodes += 1

        update: dict[str, Any] = {"node_id": node_id, "status": status}
        started_at = kwargs.get("started_at", "")
        completed_at = kwargs.get("completed_at", "")
        if started_at:
            update["started_at"] = started_at
        if completed_at:
            update["completed_at"] = completed_at

        total = self._total_nodes or 1
        # Clamp completed to total so progress never exceeds 100%
        clamped = min(self._completed_nodes, total)
        percent = int(clamped / total * 100)

        progress_block = {
            "completed_nodes": clamped,
            "total_nodes": self._total_nodes,
            "percent": percent,
        }
        self._publish("topology_update", {
            "execution_round_id": self.execution_round_id,
            "updates": [update],
            "progress": progress_block,
        })
        # Persist the incremental patch to ExecutionProgress.topology_state
        # so REST consumers see live status without waiting for the next
        # topology_init.
        try:
            self._schedule_topology_dual_write(
                "topology_update",
                {"update": update, "progress": progress_block},
            )
        except Exception:
            logger.warning(
                "Failed to schedule topology_update dual-write",
                exc_info=True,
            )

    def on_execution_started(self) -> None:
        """Emit execution_started event at the beginning of orchestration."""
        self._publish("execution_started", {
            "execution_round_id": self.execution_round_id,
            "status": "running",
        })

    def on_round_completed(
        self,
        round_number: int,
        max_rounds: int,
        acceptance: dict,
        success: bool,
    ) -> None:
        """Emit round_completed event after each inner round finishes.

        Allows the frontend to display intermediate acceptance results
        before the entire execution completes.
        """
        per_req = acceptance.get("per_requirement", {})
        total_reqs = len(per_req) if per_req else 0
        passed_reqs = sum(
            1 for r in per_req.values()
            if isinstance(r, dict) and r.get("passed")
        ) if per_req else 0
        score = acceptance.get("score", 0)

        self._publish("round_completed", {
            "execution_round_id": self.execution_round_id,
            "roundNumber": round_number,
            "maxRounds": max_rounds,
            "status": "completed" if success else "failed",
            "score": score,
            "totalRequirements": total_reqs,
            "passedRequirements": passed_reqs,
            "failedRequirements": total_reqs - passed_reqs,
            "summary": (
                f"Round {round_number}/{max_rounds}: "
                f"{score:.0%} ({'passed' if success else 'failed'})"
            ),
            "acceptance": {
                "score": score,
                "status": acceptance.get("status", "unknown"),
                "checks": acceptance.get("checks", []),
                "recommendations": acceptance.get("recommendations", []),
                "per_requirement": per_req,
                "report_s3_key": acceptance.get("report_s3_key", ""),
            },
        })

    def _schedule_topology_dual_write(
        self,
        event_type: str,
        metadata: dict[str, Any],
    ) -> None:
        """Fire-and-forget POST of a topology event to backend ingest.

        ``on_topology_init`` / ``on_topology_update`` are sync callbacks
        invoked from inside the asyncio orchestrator loop. The ingest
        client is async, so we schedule it as a task rather than blocking
        the publish path. Failures are swallowed (logged inside
        ``api_client.ingest_timeline_event``) so the SSE stream stays
        healthy even when the side-channel write fails.

        Args:
            event_type (`str`):
                ``topology_init`` or ``topology_update``.
            metadata (`dict[str, Any]`):
                Payload as expected by
                ``IngestTimelineView._dual_write_snapshot`` —
                ``{snapshot: {...}}`` for init,
                ``{update: {...}, progress: {...}}`` for update.
        """
        if not self.project_id or not self.execution_round_id:
            return
        api_client = getattr(self, "api_client", None)
        if api_client is None:
            return
        payload = dict(metadata)
        payload["execution_round_id"] = self.execution_round_id
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if not loop.is_running():
            return
        asyncio.create_task(
            api_client.ingest_timeline_event(
                event_type=event_type,
                project_id=str(self.project_id),
                agent_id="",
                message="",
                metadata=payload,
            )
        )

    def on_execution_completed(self) -> None:
        """Emit execution_completed terminal event."""
        self._publish("execution_completed", {
            "execution_round_id": self.execution_round_id,
            "status": "completed",
        })

    def on_execution_failed(self, error: str = "") -> None:
        """Emit execution_failed terminal event."""
        self._publish("execution_failed", {
            "execution_round_id": self.execution_round_id,
            "status": "failed",
            "error": error[:500],
        })

    def on_filetree_updated(
        self,
        new_files: list[str] | None = None,
        modified_files: list[str] | None = None,
        agent_name: str = "",
    ) -> None:
        """Emit filetree_updated event after artifacts are collected."""
        self._publish("filetree_updated", {
            "execution_round_id": self.execution_round_id,
            "new_files": new_files or [],
            "modified_files": modified_files or [],
            "files_count": len(new_files or []) + len(modified_files or []),
            "agent_name": agent_name,
        })

    def on_collaboration(
        self,
        sender_agent_id: str,
        sender_role: str,
        msg_type: str,
        content: str,
        *,
        target_role: str = "",
        target_agent_id: str = "",
    ) -> None:
        """Emit collaboration_message event for inter-agent communication."""
        self._publish("collaboration_message", {
            "execution_round_id": self.execution_round_id,
            "sender_agent_id": sender_agent_id,
            "sender_role": self._resolve_name(sender_role),
            "msg_type": msg_type,
            "content": content[:500],
            "target_role": target_role,
            "target_agent_id": target_agent_id,
        })


def _guess_language(file_path: str) -> str:
    """Guess programming language from file extension."""
    ext_map = {
        ".py": "python", ".js": "javascript", ".ts": "typescript",
        ".tsx": "typescriptreact", ".jsx": "javascriptreact",
        ".css": "css", ".html": "html", ".json": "json",
        ".yml": "yaml", ".yaml": "yaml", ".md": "markdown",
        ".sql": "sql", ".sh": "shell", ".go": "go",
        ".rs": "rust", ".java": "java", ".rb": "ruby",
    }
    _, ext = os.path.splitext(file_path)
    return ext_map.get(ext.lower(), "")


# -----------------------------------------------------------------------
# A2A Orchestration (reuses protocol logic from orchestrator.py)
# -----------------------------------------------------------------------

class _A2AExecutor:
    """Lightweight A2A task executor for in-container use.

    Handles the A2A streaming protocol to communicate with local
    agent processes. Extracted from A2AOrchestrator to avoid importing
    the full Django-dependent orchestrator module.
    """

    def __init__(self, sse: ContainerSSEBridge, execution_round_id: str | None = None) -> None:
        self.sse = sse
        self.execution_round_id = execution_round_id
        self._httpx_clients: dict[str, Any] = {}
        # Board task description cache.  start artifact carries the
        # description but the complete artifact only has board_task_id;
        # we cache so the complete-side dual write can locate the row.
        self._board_task_descriptions: dict[str, str] = {}
        self._board_task_started_at: dict[str, str] = {}
        # Per-task agent_id (board_tid → agent_id used by the dual-write
        # call site).  Needed by the orchestrator-exit flush to send the
        # right ``agent_id`` for tasks that were still in_progress when
        # the orchestrator shuts down.
        self._board_task_agent: dict[str, str] = {}
        # Board tasks we have already emitted a complete (or fail)
        # dual-write for.  Anything in ``_board_task_descriptions``
        # that's *not* in here is still in_progress and needs the
        # orchestrator-exit signal.
        self._board_task_completed: set[str] = set()
        # Optional hook injected by ContainerOrchestrator to write
        # AgentTaskItem rows on each artifact.  Signature:
        #   await fn(*, agent_id, description, status, started_at,
        #            completed_at, duration_minutes, task_uid)
        self._on_board_task_status_change = None
        # Optional hook injected by ContainerOrchestrator: v117-B2 repush
        # of pending tasks after a streaming reconnect.  Lives on the
        # orchestrator because it reads _task_dispatch_cache and calls
        # back into this executor.  Signature:
        #   await fn(*, agent_id, agent_url, agent_role) -> int
        self._repush_pending_on_reconnect = None

    async def execute_node(
        self,
        node_id: str,
        agent_url: str,
        agent_role: str,
        context: str,
        *,
        metadata: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Send a task to a single A2A agent and collect the result.

        Args:
            node_id: TaskGraph node ID.
            agent_url: Agent A2A URL (e.g. http://127.0.0.1:48001).
            agent_role: Agent role name.
            context: Full task context string.
            metadata: Optional A2A message metadata (e.g. type=peer_query).

        Returns:
            Dict with keys: success, output_text, artifacts, usage, error.
        """
        from a2a.client import A2AClient, A2ACardResolver
        from a2a.types import (
            Message,
            MessageSendParams,
            Part,
            Role,
            SendStreamingMessageRequest,
            Task,
            TaskArtifactUpdateEvent,
            TaskStatusUpdateEvent,
            TextPart,
        )

        output = {
            "node_id": node_id,
            "agent_role": agent_role,
            "success": False,
            "output_text": "",
            "artifacts": [],
            "usage": {},
            "error": "",
        }

        self.sse.on_agent_status(node_id, agent_role, "working", "Starting...")

        try:
            # Get or create httpx client
            if agent_url not in self._httpx_clients:
                import httpx
                self._httpx_clients[agent_url] = httpx.AsyncClient(
                    timeout=600
                )
            http_client = self._httpx_clients[agent_url]

            resolver = A2ACardResolver(
                httpx_client=http_client, base_url=agent_url
            )
            card = await resolver.get_agent_card()
            client = A2AClient(
                httpx_client=http_client, agent_card=card, url=agent_url
            )

            msg = Message(
                role=Role.user,
                parts=[Part(root=TextPart(text=context))],
                # [v117-B3]: stable messageId so server can identify continuing subscription
                messageId=f"{self.execution_round_id or ''}:{agent_role}:{node_id}",
            )
            if metadata:
                msg.metadata = metadata

            request = SendStreamingMessageRequest(
                id=str(uuid.uuid4()),
                params=MessageSendParams(message=msg),
            )

            async for event in client.send_message_streaming(request):
                result = event.root
                if hasattr(result, "error"):
                    output["error"] = str(result.error)
                    break

                inner = result.result

                if isinstance(inner, TaskStatusUpdateEvent):
                    state = inner.status.state.value
                    msg_text = ""
                    if inner.status.message and inner.status.message.parts:
                        for part in inner.status.message.parts:
                            root = (
                                part.root if hasattr(part, "root") else part
                            )
                            if hasattr(root, "text"):
                                msg_text += root.text
                    self.sse.on_agent_status(
                        node_id, agent_role, state, msg_text
                    )

                elif isinstance(inner, TaskArtifactUpdateEvent):
                    artifact = inner.artifact
                    art_data = _parse_artifact(artifact)
                    output["artifacts"].append(art_data)
                    if art_data.get("data"):
                        output["usage"] = art_data["data"].get("usage", {})
                    self.sse.on_agent_artifact(
                        node_id, agent_role, art_data.get("data", {})
                    )

                elif isinstance(inner, Task):
                    state = inner.status.state.value
                    output["success"] = state == "completed"
                    # Extract text from Task status message
                    if inner.status and inner.status.message:
                        msg = inner.status.message
                        for part in (msg.parts if hasattr(msg, "parts") else []):
                            root = (
                                part.root
                                if hasattr(part, "root")
                                else part
                            )
                            if hasattr(root, "text"):
                                output["output_text"] += root.text
                    # Extract from artifacts
                    if hasattr(inner, "artifacts") and inner.artifacts:
                        for artifact in inner.artifacts:
                            for part in (artifact.parts or []):
                                root = (
                                    part.root
                                    if hasattr(part, "root")
                                    else part
                                )
                                if hasattr(root, "text"):
                                    output["output_text"] += root.text
                    if not output["success"] and not output["output_text"]:
                        output["error"] = f"Task ended: {state}"

                elif isinstance(inner, Message):
                    for part in inner.parts:
                        root = (
                            part.root if hasattr(part, "root") else part
                        )
                        if hasattr(root, "text"):
                            output["output_text"] += root.text

            if not output["error"] and (output["artifacts"] or output["output_text"]):
                output["success"] = True

        except Exception as exc:
            logger.exception("[%s] A2A request failed", agent_role)
            output["error"] = str(exc)

        status = "completed" if output["success"] else "failed"
        msg = (
            output["output_text"][:200]
            if output["success"]
            else output["error"][:200]
        )
        self.sse.on_agent_status(node_id, agent_role, status, msg)
        return output

    # ------------------------------------------------------------------
    # Agent TaskBoard REST helpers
    # ------------------------------------------------------------------

    async def _get_http_client(self, agent_url: str) -> Any:
        """Get or create an httpx client for the given agent URL."""
        if agent_url not in self._httpx_clients:
            import httpx

            self._httpx_clients[agent_url] = httpx.AsyncClient(
                timeout=600
            )
        return self._httpx_clients[agent_url]

    async def push_tasks_to_agent(
        self,
        agent_url: str,
        tasks: list[dict],
    ) -> dict | None:
        """Push tasks to an agent's task board via POST /taskboard/tasks.

        Args:
            agent_url: Agent's base URL (e.g. http://127.0.0.1:48001).
            tasks: List of task dicts with keys: task_id, description,
                metadata, parent_task_id, etc.

        Returns:
            Updated board state dict, or None on failure.
        """
        tasks = [_append_rules_recap(t) for t in tasks]
        client = await self._get_http_client(agent_url)
        try:
            resp = await client.post(
                f"{agent_url}/taskboard/tasks",
                json={"tasks": tasks},
            )
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            body = ""
            if hasattr(exc, "response") and exc.response is not None:
                try:
                    body = exc.response.text[:300]
                except Exception:
                    pass
            logger.error(
                "Failed to push %d tasks to %s (HTTP %s): %s — %s",
                len(tasks), agent_url, status, exc, body,
            )
            return None

    async def clear_agent_board(self, agent_url: str) -> bool:
        """Clear completed/failed tasks from an agent's board.

        Called before pushing fix-round tasks to prevent task ID conflicts
        with entries from previous rounds.

        Args:
            agent_url: Agent's base URL.

        Returns:
            True if the board was cleared successfully.
        """
        client = await self._get_http_client(agent_url)
        try:
            resp = await client.delete(f"{agent_url}/taskboard/tasks")
            resp.raise_for_status()
            return True
        except Exception:
            logger.warning(
                "Failed to clear agent board at %s", agent_url,
                exc_info=True,
            )
            return False

    async def update_agent_task(
        self,
        agent_url: str,
        task_id: str,
        status: str | None = None,
        output: str | None = None,
        error: str | None = None,
        metadata: dict[str, str] | None = None,
    ) -> dict | None:
        """Update a task on agent's board via PATCH /taskboard/tasks/{id}.

        Args:
            agent_url: Agent's base URL.
            task_id: Task ID to update.
            status: New status (pending, in_progress, completed, failed, blocked).
            output: Task output text.
            error: Error message.
            metadata: Additional metadata to merge.

        Returns:
            Updated task dict, or None on failure.
        """
        client = await self._get_http_client(agent_url)
        body: dict[str, Any] = {}
        if status is not None:
            body["status"] = status
        if output is not None:
            body["output"] = output
        if error is not None:
            body["error"] = error
        if metadata is not None:
            body["metadata"] = metadata

        try:
            resp = await client.patch(
                f"{agent_url}/taskboard/tasks/{task_id}",
                json=body,
            )
            resp.raise_for_status()
            return resp.json()
        except Exception:
            logger.warning(
                "Failed to update task %s on %s",
                task_id, agent_url, exc_info=True,
            )
            return None

    async def insert_tasks_to_agent(
        self,
        agent_url: str,
        tasks: list[dict],
        after_task_id: str | None = None,
    ) -> dict | None:
        """Insert new tasks into agent's board via POST /taskboard/tasks/insert.

        Used for mid-execution requirement changes.

        Args:
            agent_url: Agent's base URL.
            tasks: List of task dicts to insert.
            after_task_id: Insert after this task (None = append at end).

        Returns:
            Insert result dict, or None on failure.
        """
        tasks = [_append_rules_recap(t) for t in tasks]
        client = await self._get_http_client(agent_url)
        try:
            resp = await client.post(
                f"{agent_url}/taskboard/tasks/insert",
                json={
                    "after_task_id": after_task_id,
                    "tasks": tasks,
                },
            )
            resp.raise_for_status()
            return resp.json()
        except Exception:
            logger.warning(
                "Failed to insert tasks to %s", agent_url, exc_info=True,
            )
            return None

    async def get_agent_taskboard(
        self,
        agent_url: str,
    ) -> dict | None:
        """Fetch agent's task board state via GET /taskboard.

        Returns:
            Board state dict, or None on failure.
        """
        client = await self._get_http_client(agent_url)
        try:
            resp = await client.get(f"{agent_url}/taskboard")
            resp.raise_for_status()
            return resp.json()
        except Exception:
            logger.warning(
                "Failed to get taskboard from %s", agent_url, exc_info=True,
            )
            return None

    async def execute_board(
        self,
        agent_url: str,
        agent_role: str,
        context: str,
        on_task_complete: Any = None,
        on_task_failed: Any = None,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        """Trigger board-driven execution on an agent.

        Sends a single A2A message to the agent. Because the agent's board
        already has tasks, the executor enters board mode and processes all
        pending tasks sequentially.

        Per-task progress is reported via ``board-task-*`` artifacts.
        If *on_task_complete* / *on_task_failed* callbacks are provided
        they are called with ``(board_task_id, artifact_data)`` for each
        per-task artifact so the orchestrator can update its topology.

        Args:
            agent_url: Agent's A2A URL (e.g. ``http://127.0.0.1:48001``).
            agent_role: Agent role name.
            context: Supplementary context included in the A2A message.
            on_task_complete: ``async (task_id, data) -> None`` callback.
            on_task_failed: ``async (task_id, data) -> None`` callback.

        Returns:
            Dict with keys: success, task_results, usage, error.
        """
        from a2a.client import A2AClient, A2ACardResolver
        from a2a.types import (
            Message,
            MessageSendParams,
            Part,
            Role,
            SendStreamingMessageRequest,
            Task,
            TaskArtifactUpdateEvent,
            TaskStatusUpdateEvent,
            TextPart,
        )

        output: dict[str, Any] = {
            "agent_role": agent_role,
            "success": False,
            "task_results": [],
            "usage": {},
            "error": "",
        }

        self.sse.on_agent_status("board", agent_role, "working", "Board execution started")

        import httpx

        max_reconnects = 10
        http_client = None
        _consecutive_fails = 0
        _seen_task_ids: set[str] = set()

        while _consecutive_fails <= max_reconnects:
            try:
                # Board streaming needs its OWN httpx client with NO
                # read timeout.  Board execution can take hours.
                http_client = httpx.AsyncClient(
                    timeout=httpx.Timeout(
                        timeout=None,   # no overall / read timeout
                        connect=30.0,   # 30s connect timeout only
                    ),
                )

                resolver = A2ACardResolver(
                    httpx_client=http_client, base_url=agent_url
                )
                card = await resolver.get_agent_card()
                client = A2AClient(
                    httpx_client=http_client, agent_card=card, url=agent_url
                )

                request = SendStreamingMessageRequest(
                    id=str(uuid.uuid4()),
                    params=MessageSendParams(
                        message=Message(
                            role=Role.user,
                            parts=[Part(root=TextPart(text=context or "Execute your task board."))],
                            # [v117-B3]: stable messageId so server identifies same subscription on reconnect
                            messageId=f"{self.execution_round_id or ''}:{agent_id or agent_role}",
                        ),
                    ),
                )
                _seen_task_ids = {
                    r.get("board_task_id", "")
                    for r in output["task_results"]
                    if r.get("board_task_id")
                }

                # Recover from artifacts lost during streaming
                # disconnects: on reconnect, query the agent's
                # taskboard and fire callbacks for any tasks the
                # agent has marked completed but whose per-task
                # artifact never reached us.  Without this, a
                # transient disconnect permanently desyncs
                # orchestrator progress and cross-agent deps.
                if _consecutive_fails > 0:
                    board_state = await self.get_agent_taskboard(
                        agent_url,
                    )
                    if board_state:
                        for t in board_state.get("tasks", []):
                            tid = t.get("task_id", "")
                            if (
                                tid
                                and tid != "_meta"
                                and t.get("status") == "completed"
                                and tid not in _seen_task_ids
                            ):
                                recovered = {
                                    "board_task_id": tid,
                                    "success": True,
                                    "delivered": False,
                                    "elapsed_seconds": 0.0,
                                    "usage": {},
                                    "error": "",
                                    "recovered_on_reconnect": True,
                                }
                                output["task_results"].append(
                                    recovered,
                                )
                                _seen_task_ids.add(tid)
                                logger.info(
                                    "[%s] Recovered lost artifact "
                                    "for completed task %s",
                                    agent_role, tid,
                                )
                                if on_task_complete:
                                    await on_task_complete(
                                        tid, recovered,
                                    )

                # v117-B2: re-push in-flight tasks before resuming stream so
                # the agent's persistent board (v117-B1) is fully synced.
                # The repush logic lives on ContainerOrchestrator (it owns
                # _task_dispatch_cache); it is injected as a hook at
                # executor construction — calling it as a method of this
                # executor raised AttributeError on every reconnect.
                if _consecutive_fails > 0 and self._repush_pending_on_reconnect:
                    try:
                        await self._repush_pending_on_reconnect(
                            agent_id=agent_id or agent_role,
                            agent_url=agent_url,
                            agent_role=agent_role,
                        )
                    except Exception as exc:  # pylint: disable=broad-except
                        logger.warning(
                            "[v117-B2] repush pre-stream error: %r", exc
                        )

                async for event in client.send_message_streaming(request):
                    result = event.root
                    if hasattr(result, "error"):
                        output["error"] = str(result.error)
                        break

                    inner = result.result

                    if isinstance(inner, TaskStatusUpdateEvent):
                        state = inner.status.state.value
                        msg_text = ""
                        if inner.status.message and inner.status.message.parts:
                            for part in inner.status.message.parts:
                                root = (
                                    part.root if hasattr(part, "root") else part
                                )
                                if hasattr(root, "text"):
                                    msg_text += root.text
                        self.sse.on_agent_status(
                            "board", agent_role, state, msg_text
                        )

                    elif isinstance(inner, TaskArtifactUpdateEvent):
                        artifact = inner.artifact
                        art_data = _parse_artifact(artifact)
                        art_id = art_data.get("artifact_id", "")

                        if art_id.startswith("board-task-start-"):
                            # New event: sidecar fires this the moment
                            # board.start_task() flips a task to
                            # in_progress.  Carries description +
                            # started_at so the WorkSpace gantt can
                            # render the bar starting at the right
                            # absolute time.
                            data = art_data.get("data", {})
                            board_tid = data.get("board_task_id", "")
                            description = data.get("description", "")
                            started_at = data.get("started_at", "")
                            if board_tid and description:
                                self._board_task_descriptions[board_tid] = description
                                if started_at:
                                    self._board_task_started_at[board_tid] = started_at
                                self._board_task_agent[board_tid] = (
                                    agent_id or agent_role
                                )
                            logger.info(
                                "[%s] RECV %s started_at=%s",
                                agent_role, art_id, started_at,
                            )
                            if (
                                self._on_board_task_status_change
                                and description
                            ):
                                try:
                                    await self._on_board_task_status_change(
                                        agent_id=agent_id or agent_role,
                                        description=description,
                                        status="in_progress",
                                        started_at=started_at,
                                        completed_at=None,
                                        duration_minutes=None,
                                        task_uid=board_tid,
                                    )
                                except Exception:
                                    logger.warning(
                                        "[%s] start dual-write failed",
                                        agent_role, exc_info=True,
                                    )

                        elif art_id.startswith("board-task-"):
                            data = art_data.get("data", {})
                            board_tid = data.get("board_task_id", "")
                            task_success = data.get("success", False)
                            logger.info(
                                "[%s] RECV %s success=%s",
                                agent_role, art_id, task_success,
                            )
                            # Deduplicate: skip replayed results on reconnect
                            if board_tid and board_tid in _seen_task_ids:
                                logger.info(
                                    "[%s] SKIP %s (dedupe)",
                                    agent_role, art_id,
                                )
                                continue
                            output["task_results"].append(data)
                            if board_tid:
                                _seen_task_ids.add(board_tid)
                                # Mark this task as completed so the
                                # exit-time flush doesn't double-emit
                                # a cancel signal for it.
                                self._board_task_completed.add(board_tid)

                            # Dual-write completion so WorkSpace gantt
                            # can freeze the bar at the right end.
                            cached_description = (
                                self._board_task_descriptions.get(board_tid, "")
                            )
                            cached_started_at = (
                                self._board_task_started_at.get(board_tid)
                            )
                            elapsed_seconds = data.get("elapsed_seconds") or 0
                            duration_minutes = (
                                int(max(1, round(elapsed_seconds / 60)))
                                if elapsed_seconds > 0 else None
                            )
                            if (
                                self._on_board_task_status_change
                                and cached_description
                            ):
                                from datetime import datetime, timezone
                                try:
                                    await self._on_board_task_status_change(
                                        agent_id=agent_id or agent_role,
                                        description=cached_description,
                                        status=(
                                            "completed" if task_success else "failed"
                                        ),
                                        started_at=cached_started_at,
                                        completed_at=datetime.now(
                                            timezone.utc
                                        ).isoformat(),
                                        duration_minutes=duration_minutes,
                                        task_uid=board_tid,
                                    )
                                except Exception:
                                    logger.warning(
                                        "[%s] complete dual-write failed",
                                        agent_role, exc_info=True,
                                    )

                            if board_tid:
                                if task_success and on_task_complete:
                                    await on_task_complete(board_tid, data)
                                elif not task_success and on_task_failed:
                                    await on_task_failed(board_tid, data)

                        elif art_id == "board-summary":
                            data = art_data.get("data", {})
                            output["usage"] = data.get("usage", {})
                            output["task_results"] = (
                                data.get("task_results", output["task_results"])
                            )

                    elif isinstance(inner, Task):
                        state = inner.status.state.value
                        output["success"] = state == "completed"
                        if not output["success"]:
                            output["error"] = f"Board execution ended: {state}"

                    elif isinstance(inner, Message):
                        pass

                # Streaming ended normally — no reconnect needed
                break

            except Exception as exc:
                if http_client:
                    await http_client.aclose()
                    http_client = None

                # Reconnectable errors: TCP disconnect, A2A server
                # restarting after agent's killall/pkill, 503 errors.
                _exc_str = str(exc).lower()
                reconnectable = (
                    "RemoteProtocolError" in type(exc).__name__
                    or "RemoteProtocolError" in str(exc)
                    or "ConnectionReset" in type(exc).__name__
                    or "A2AClientHTTPError" in type(exc).__name__
                    or "peer closed" in _exc_str
                    or "503" in str(exc)
                    or "connection" in _exc_str
                )
                if reconnectable and _consecutive_fails < max_reconnects:
                    # Reset counter if streaming made genuine progress
                    _current_ids = {
                        r.get("board_task_id", "")
                        for r in output["task_results"]
                        if r.get("board_task_id")
                    }
                    _genuinely_new = _current_ids - _seen_task_ids
                    if _genuinely_new:
                        logger.info(
                            "[%s] Streaming progressed (%d new "
                            "task(s): %s), resetting reconnect "
                            "counter",
                            agent_role, len(_genuinely_new),
                            ", ".join(list(_genuinely_new)[:3]),
                        )
                        _seen_task_ids = _current_ids
                        _consecutive_fails = 0
                    else:
                        _consecutive_fails += 1
                    wait = 5 * min(_consecutive_fails + 1, 5)
                    logger.warning(
                        "[%s] Streaming disconnected (%s), "
                        "reconnecting in %ds (%d/%d consecutive "
                        "fails, %d results so far)",
                        agent_role, type(exc).__name__,
                        wait, _consecutive_fails, max_reconnects,
                        len(output["task_results"]),
                    )
                    await asyncio.sleep(wait)
                    continue

                logger.exception("[%s] Board execution failed", agent_role)
                output["error"] = str(exc)
                break

        # Recompute success from actual per-task results
        if output["task_results"]:
            explicit_failures = [
                r for r in output["task_results"]
                if r.get("success") is False
            ]
            if (
                len(explicit_failures) == 0
                and len(output["task_results"]) > 0
            ):
                output["success"] = True
                output["error"] = ""

        if http_client:
            await http_client.aclose()

        status = "completed" if output["success"] else "failed"
        self.sse.on_agent_status("board", agent_role, status, "")
        return output

    async def close(self) -> None:
        """Close all httpx clients."""
        for client in self._httpx_clients.values():
            await client.aclose()
        self._httpx_clients.clear()


def _parse_artifact(artifact: Any) -> dict[str, Any]:
    """Extract data from an A2A Artifact object."""
    result: dict[str, Any] = {
        "artifact_id": getattr(artifact, "artifact_id", ""),
        "name": getattr(artifact, "name", ""),
        "text": "",
        "data": {},
    }
    for part in getattr(artifact, "parts", []):
        root = part.root if hasattr(part, "root") else part
        if hasattr(root, "text"):
            result["text"] += root.text
        elif hasattr(root, "data"):
            result["data"].update(root.data)
    return result


# -----------------------------------------------------------------------
# Requirement watcher context (shared mutable state for the watcher task)
# -----------------------------------------------------------------------

from dataclasses import dataclass, field as dc_field


@dataclass
class _RequirementWatcherContext:
    """Mutable state shared between the requirement watcher and its handlers.

    Passed by reference to ``_requirement_watcher`` and all ``_handle_*``
    methods so they can update bookkeeping indices in-place.
    """

    conversation_id: str

    # Existing graph indices (same objects used by board execution)
    node_agent: dict[str, str]               # node_id -> agent_id
    agent_tasks_map: dict[str, list[dict]]   # agent_id -> [task dicts]
    dependents_map: dict[str, list[tuple[str, str]]]
    cross_blocks: dict[str, set[str]]
    completed: set[str]

    # Known requirement state — populated on first change event
    known_requirement_ids: set[str] = dc_field(default_factory=set)
    known_requirements: dict[str, dict] = dc_field(default_factory=dict)

    # requirement_id -> list of task_ids created for it
    requirement_task_map: dict[str, list[str]] = dc_field(default_factory=dict)

    # Tasks whose completion should trigger a rollback insertion
    # key: in-progress task_id, value: {requirement_id, content, agent_id}
    pending_rollbacks: dict[str, dict] = dc_field(default_factory=dict)


# -----------------------------------------------------------------------
# Composer helper — module-level (no class dependency)
# -----------------------------------------------------------------------

def _composer_skill_md_for_agent(
    *,
    agent_data: dict,
    registry: "SkillRegistry | None" = None,
) -> "str | None":
    """通过 Composer 装一份 agent 的 SKILL.md。

    Args:
        agent_data (`dict`):
            Agent metadata (agent_id / name / role / tags / domains / skill_ids).
        registry (`SkillRegistry | None`, optional):
            Pre-loaded skill registry; if ``None``, loads from default path.

    Returns:
        `str | None`:
            Rendered SKILL.md content with frontmatter; returns ``None`` to
            signal fallback to legacy ``_format_skill_md`` (registry miss /
            empty product / any exception).
    """
    try:
        from orchestration.composer.composer import Composer
        from orchestration.composer.builtin_skills import BUILTIN_SKILLS
        from orchestration.composer.models import BodyTier, Preset
        from orchestration.composer.skill_registry import SkillRegistry
        if registry is None:
            reg_path = os.environ.get(
                "HIVECORE_SKILL_REGISTRY_PATH",
                "deliverables/skills/registry.json",
            )
            registry = SkillRegistry.load(reg_path)

        skill_ids = list(agent_data.get("skill_ids", []) or [])
        if not skill_ids:
            return None  # 没有 explicit skill_ids → fallback to LLM path
        composer = Composer(registry=registry, builtin_skills=BUILTIN_SKILLS)
        preset = Preset(
            body_tier=BodyTier.WORKSHOP,
            skill_ids=skill_ids,
            role=agent_data.get("role", ""),
        )
        out = composer.assemble(preset)
        # 拼一个完整 SKILL.md frontmatter，与 _format_skill_md 字段对齐
        aid = agent_data.get("agent_id", "agent")
        name = agent_data.get("name", aid)
        role = agent_data.get("role", "")
        tags = agent_data.get("tags", [])
        domains = agent_data.get("domains", [])
        all_tags = list(dict.fromkeys(tags + domains))  # dedupe, keep order
        tags_str = ", ".join(all_tags) if all_tags else name
        desc = f"{name} — {role}" if role else name
        front = (
            "---\n"
            f"name: {aid}\n"
            f'description: "{desc}"\n'
            f"tags: [{tags_str}]\n"
            "user-invocable: false\n"
            "allowed-tools: Read, Grep, Glob, Bash(python3 *), "
            "mcp__mcp-metaso__metaso_search, mcp__mcp-metaso__metaso_reader\n"
            "---\n\n"
        )
        body = out.claude_md.strip()
        if not body:
            return None
        return front + body + "\n"
    except Exception:
        logger.warning(
            "[Composer] _composer_skill_md_for_agent failed; falling back",
            exc_info=True,
        )
        return None


# -----------------------------------------------------------------------
# P-G.4 Task 7: user-consent pause-and-wait gate for skill install.
#
# Synchronous on purpose — the tests (and the in-flight ContainerOrchestrator
# call site) wrap it via ``asyncio.to_thread`` so we don't block the loop.
# The API client is duck-typed: any object with ``.post(path, body)``,
# ``.get(path)`` and ``.decide_proposal(round_id=, proposal_id=, final_skills=)``
# works. In production this is :class:`HiveCoreAPIClient`; in unit tests it's
# a ``MagicMock``.
# -----------------------------------------------------------------------

def _wait_for_skill_approval(
    *,
    api_client,
    round_id,
    round_seq: int,
    proposed_skills: list[dict],
    auto_install: list[str],
    auto_created_skills: list[dict] | None = None,
    poll_interval_sec: float = 10.0,
    timeout_sec: float = 24 * 3600,
) -> dict:
    """Submit a SkillProposal and block until user decides (or timeout).

    Behaviour matrix:
      * ``proposed_skills == []``  → return ``auto_install`` as final;
        no POST/GET issued. (``decided_via='auto_approved_empty'``).
        If ``auto_created_skills`` is non-empty we POST a *noop*
        proposal first so the UI can display what was minted without
        any approve/reject buttons.
      * user approves              → ``auto_install`` ∪ ``user.final_skills``.
      * user rejects (empty list)  → ``auto_install`` only; proposed
        skills land in ``rejected_skills``.
      * 24h timeout                → calls ``decide_proposal(final_skills=[])``
        on the API client, then returns ``auto_install`` only.

    Args:
        api_client:
            Duck-typed client. Must support
            ``.post(path, body) → dict``,
            ``.get(path) → dict`` (or list — both shapes tolerated),
            ``.decide_proposal(round_id=, proposal_id=, final_skills=) → dict``.
            :class:`HiveCoreAPIClient` is the production impl.
        round_id:
            UUID (or string) of the execution round.
        round_seq (`int`):
            0 for the initial round, ≥1 for fix rounds.
        proposed_skills (`list[dict]`):
            Skills requiring user approval. Each item must include
            ``name``; cost/royalty metadata is optional.
        auto_install (`list[str]`):
            Platform + already-granted skill names; installed unconditionally.
        auto_created_skills (`list[dict] | None`, optional):
            P-G.5: read-only metadata about skills the orchestrator
            auto-created via skillscreator during this round. Forwarded
            to the SkillProposal payload for UI display; the user cannot
            reject them (they have already been created and registered).
            Each entry is shaped
            ``{'name': str, 'requested_by_agents': list[str]}``.
            Defaults to ``None`` (treated as empty list).
        poll_interval_sec (`float`, optional):
            Seconds between polls. Defaults to 10s. Tests use 0.01s.
        timeout_sec (`float`, optional):
            Hard ceiling before auto-rejecting. Defaults to 24h.

    Returns:
        `dict`:
            Keys ``final_skills`` (list[str]), ``rejected_skills``
            (list[str]), ``decided_via`` (one of ``auto_approved_empty``,
            ``approved``, ``auto_approved``, ``rejected``, ``auto_rejected``,
            ``auto_rejected_timeout``) and ``proposal_id`` (int | None).
    """
    import time

    auto_created_skills = auto_created_skills or []

    if not proposed_skills:
        # Only created skills exist (and no catalog proposals) → POST
        # a "noop proposal" so the UI can record auto_created_skills
        # for display.  Best-effort: a failure here does not abort the
        # round (the skills are already created and registered).
        if auto_created_skills:
            try:
                api_client.post(
                    f'/api/v1/rounds/{round_id}/skill-proposals/',
                    {
                        'round_seq': round_seq,
                        'proposed_skills': [],
                        'auto_created_skills': auto_created_skills,
                    },
                )
            except Exception:
                logger.warning(
                    '[P-G.5] noop proposal POST for auto_created failed',
                    exc_info=True,
                )
        return {
            'final_skills': list(auto_install),
            'rejected_skills': [],
            'decided_via': 'auto_approved_empty',
            'proposal_id': None,
        }

    create_path = f'/api/v1/rounds/{round_id}/skill-proposals/'
    body = {
        'round_seq': round_seq,
        'proposed_skills': proposed_skills,
        'auto_created_skills': auto_created_skills,
    }
    created = api_client.post(create_path, body)
    proposal_id = created['id']

    deadline = time.time() + timeout_sec
    poll_path = create_path  # list endpoint shares the create URL
    proposed_names = {item['name'] for item in proposed_skills}

    def _extract_item(listing):
        """Tolerate three GET response shapes:

        * paginated dict ``{results: [...], count: ...}``
        * bare list ``[...]``
        * single-dict (test fakes return one object).
        """
        if isinstance(listing, dict):
            if 'results' in listing:
                return next(
                    (it for it in listing['results']
                     if it.get('id') == proposal_id),
                    None,
                )
            if listing.get('id') == proposal_id:
                return listing
            return None
        if isinstance(listing, list):
            return next(
                (it for it in listing if it.get('id') == proposal_id),
                None,
            )
        return None

    while time.time() < deadline:
        item = _extract_item(api_client.get(poll_path))
        status = (item or {}).get('status', 'pending')

        if status in ('approved', 'auto_approved'):
            user_choice = (item or {}).get('final_skills') or []
            final = sorted(set(list(auto_install) + list(user_choice)))
            rejected = sorted(proposed_names - set(user_choice))
            return {
                'final_skills': final,
                'rejected_skills': rejected,
                'decided_via': status,
                'proposal_id': proposal_id,
            }
        if status in ('rejected', 'auto_rejected'):
            return {
                'final_skills': list(auto_install),
                'rejected_skills': sorted(proposed_names),
                'decided_via': status,
                'proposal_id': proposal_id,
            }
        time.sleep(poll_interval_sec)

    # Timeout — try to auto-reject via the API. The decide endpoint
    # returns 409 if the proposal is already decided (race: user
    # approved at exactly the same moment as our deadline). On any
    # error, re-fetch and reconcile to whatever the API arbitrated so
    # we never orphan skills the user actually approved.
    try:
        api_client.decide_proposal(
            round_id=round_id, proposal_id=proposal_id, final_skills=[],
        )
        return {
            'final_skills': list(auto_install),
            'rejected_skills': sorted(proposed_names),
            'decided_via': 'auto_rejected_timeout',
            'proposal_id': proposal_id,
        }
    except Exception:
        logger.warning(
            "[P-G.4] decide_proposal(timeout auto-reject) failed; "
            "reconciling with server state",
            exc_info=True,
        )
        item = _extract_item(api_client.get(poll_path))
        status = (item or {}).get('status', 'auto_rejected_timeout')
        user_choice = (item or {}).get('final_skills') or []
        if status in ('approved', 'auto_approved'):
            final = sorted(set(list(auto_install) + list(user_choice)))
            return {
                'final_skills': final,
                'rejected_skills': sorted(proposed_names - set(user_choice)),
                'decided_via': status,
                'proposal_id': proposal_id,
            }
        # Server rejected, stayed pending, or fetch failed — treat as
        # the original timeout auto-reject.
        return {
            'final_skills': list(auto_install),
            'rejected_skills': sorted(proposed_names),
            'decided_via': 'auto_rejected_timeout',
            'proposal_id': proposal_id,
        }


def _split_skill_sources(plans: dict) -> tuple[dict[str, list[str]], list[dict]]:
    """Split R4 ``repos[].skills`` into ``(catalog_by_agent, create_specs)``.

    Walks every agent plan's ``repos[].skills`` and routes each
    ``{name, source, reason}`` entry into one of two streams based on
    ``source``:

      * ``"catalog"`` → goes into ``catalog_by_agent[agent_id]`` so the
        existing Phase A :func:`build_proposal` flow can decide
        auto-install vs user-approval.
      * ``"create"`` → goes into ``create_specs`` for
        :func:`trigger_skill_creation` to auto-generate via skillscreator.

    Unknown ``source`` values are logged and skipped — never raised —
    so a single R4 schema slip doesn't abort the round.

    Args:
        plans:
            Map of ``agent_id`` → submit_plan dict (R4 LLM output).
            Plans without a ``repos`` key or with empty skills lists
            are tolerated and contribute nothing to either stream.

    Returns:
        `tuple[dict[str, list[str]], list[dict]]`:
            Pair of:
              - ``catalog_by_agent``: dict[agent_id, list[skill_name]]
                shaped the way :func:`build_proposal` expects.
              - ``create_specs``: list of
                ``{name, reason, requested_by_agent}`` dicts. The same
                agent may appear multiple times if it asked for several
                create-skills; dedup by name is the trigger's
                responsibility (see P-G.5 §P3 in skill_creator_trigger).
    """
    catalog_by_agent: dict[str, list[str]] = {}
    create_specs: list[dict] = []
    for agent_id, plan in (plans or {}).items():
        for repo in (plan or {}).get('repos', []) or []:
            for skill in (repo or {}).get('skills', []) or []:
                name = skill.get('name')
                source = skill.get('source')
                if not name or not source:
                    continue
                if source == 'catalog':
                    catalog_by_agent.setdefault(agent_id, []).append(name)
                elif source == 'create':
                    create_specs.append({
                        'name': name,
                        'reason': skill.get('reason', ''),
                        'requested_by_agent': agent_id,
                    })
                else:
                    logger.warning(
                        '[P-G.5] unknown skill source %r on %s/%s, skipping',
                        source, agent_id, name,
                    )
    return catalog_by_agent, create_specs


def _run_lookup_skills(*, api_client, query: str) -> list[dict]:
    """Execute a catalog search via HTTP, return top 50 items (P-G.5 P4).

    Used by the R4 LLM tool-use loop to let the agent discover what
    skills exist in the catalog before deciding which to suggest.

    Args:
        api_client:
            HiveCoreAPIClient with sync .get(path).
        query (`str`):
            Search term (matches name + description_short server-side).
            Empty string returns top 50 of full catalog.

    Returns:
        `list[dict]`: Each item has at minimum {name, description_short}.
            Hard-capped at 50 entries (P-G.5 P4 decision).
    """
    import urllib.parse
    safe = urllib.parse.quote(query or '', safe='')
    path = f'/api/v1/skills/?search={safe}&page_size=50'
    resp = api_client.get(path)
    if isinstance(resp, dict):
        items = resp.get('results', [])
    elif isinstance(resp, list):
        items = resp
    else:
        items = []
    return items[:50]


# -----------------------------------------------------------------------
# P-G.5: shared tool schemas (consensus + single-agent paths both use)
# -----------------------------------------------------------------------

def _make_lookup_skills_tool() -> dict:
    """Return the ``lookup_skills`` tool schema used in R4 plan loops.

    Shared between the multi-agent consensus path
    (``_run_consensus._call_agent_plan_tool``) and the single-agent
    fast-path (``_run_planning_phase``) so both can discover catalog
    skills before filling ``repos[].skills`` on the plan.
    """
    return {
        "name": "lookup_skills",
        "description": (
            "查询 catalog 中的可用 skill。返回 top 50 个匹配,每项含 "
            "{name, description_short}。先用这个工具发现你要写的代码 "
            "可能用到的 skill,再决定每个 repo 的 skills 列表填到 "
            "submit_plan 的 repos[].skills 里。"
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": (
                        "搜索关键词(在 name 或 description_short 里 "
                        "匹配)。空字符串返回 catalog 头 50 项。"
                    ),
                },
            },
            "required": ["query"],
        },
    }


def _make_submit_plan_tool() -> dict:
    """Return the ``submit_plan`` tool schema for the R4 plan tool loop.

    Plan schema mirrors what consensus path emits, including the
    ``repos[].skills`` field that lets the agent declare which skills
    (catalog or create) each repo needs.
    """
    return {
        "name": "submit_plan",
        "description": "提交你的详细执行计划",
        "input_schema": {
            "type": "object",
            "properties": {
                "subtasks": {
                    "type": "array",
                    "description": "子任务列表",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "description": {"type": "string"},
                            "parent_requirements": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "对应的需求 ID 列表",
                            },
                            "files": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "涉及的文件路径",
                            },
                            "depends_on": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "依赖的子任务 ID",
                            },
                        },
                        "required": [
                            "id", "description",
                            "parent_requirements", "files",
                        ],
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
                "estimated_files": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "repos": {
                    "type": "array",
                    "description": (
                        "你负责的每个仓库的 skill 决策。每个 repo 列出"
                        "本次需要装的 skill 列表,每项标 source: catalog "
                        "(从已有 catalog 选,需用户审批) 或 create "
                        "(catalog 没合适的,容器内现造,无需审批)。可选 — "
                        "如果不需要额外 skill,留空。"
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {
                                "type": "string",
                                "description": (
                                    "仓库名(对应 R2 consensus 的 repos[].name)"
                                ),
                            },
                            "skills": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "name": {
                                            "type": "string",
                                            "description": (
                                                "Skill kebab-case 名称。"
                                                "source=catalog 时必须是 lookup_skills "
                                                "返回过的名字;source=create 时 LLM 自定 "
                                                "(必须是 kebab-case 且具体到使用场景)"
                                            ),
                                        },
                                        "source": {
                                            "type": "string",
                                            "enum": ["catalog", "create"],
                                            "description": (
                                                "catalog: 装 catalog 已有 skill (走 "
                                                "SkillProposal 让 user 审批);"
                                                "create: catalog 没合适的,本轮容器内 "
                                                "现造一个 (无需 user 审批,但用户能看)"
                                            ),
                                        },
                                        "reason": {
                                            "type": "string",
                                            "description": (
                                                "为什么需要这个 skill。source=create 时,"
                                                "这段也是 skillscreator 写 SKILL.md 的 "
                                                "specification 输入,务必详细。"
                                            ),
                                        },
                                    },
                                    "required": ["name", "source"],
                                },
                            },
                        },
                        "required": ["name"],
                    },
                },
            },
            "required": ["subtasks", "estimated_files"],
        },
    }


# -----------------------------------------------------------------------
# Main Container Orchestrator
# -----------------------------------------------------------------------

class ContainerOrchestrator:
    """Orchestrate multi-agent execution inside a single container.

    Manages the full lifecycle including multi-round retry:
    repo init, agent process spawning, DAG execution, branch merging,
    acceptance validation, retry on failure, and S3 upload.

    All rounds execute within the same container — no need to
    re-launch containers or involve Celery for retries.

    Args:
        config: Parsed configuration dict containing:
            - graph_data: TaskGraph dict (nodes, node_dependencies)
            - agent_configs: List of agent config dicts
            - llm_config: LLM credentials and settings
            - execution_round_id: UUID string
            - tenant_id: UUID string
            - project_id: Project ID string
            - requirement: Original user requirement text
            - max_rounds: Max retry rounds (default 3)
            - skip_acceptance: Whether to skip acceptance (default False)
    """

    # Acceptance threshold: 90% required for PASSED
    ACCEPTANCE_THRESHOLD = 0.9

    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        # Build cli_config once and stash it in self.config so downstream
        # consumers (v135 _reverify_after_roundtable, adversarial-loop
        # formatter, anything else that reads self.config["cli_config"])
        # don't silently get {} when no one bothered to pre-set it.
        # Mirrors the local construction at _run_plan_critique_for_subtask
        # and the legacy code path around line 17540.
        _llm_cfg = config.get("llm_config", {}) or {}
        _cli_cfg = dict(_llm_cfg)
        _acc_cfg = config.get("acceptance_llm_config", {}) or {}
        if _acc_cfg.get("anthropic_api_key"):
            _cli_cfg.update(_acc_cfg)
        _cli_cfg["disable_thinking"] = True
        config["cli_config"] = _cli_cfg
        self.execution_round_id = config["execution_round_id"]
        self.tenant_id = config["tenant_id"]
        self.project_id = config.get("project_id", "")
        self.requirement = config.get("requirement", "")
        self.max_rounds = config.get("max_rounds", 99)
        self.skip_acceptance = config.get("skip_acceptance", False)

        from .workspace_manager import WorkspaceManager

        self.workspace = WorkspaceManager(
            repo_dir="/workspace/repo",
            worktree_base="/workspace",
            project_id=self.project_id,
        )
        self._use_delivery_repo = config.get("use_delivery_repo", True)
        self._repo_layout: dict[str, list[str]] | None = None

        self._sidecar_mode = os.environ.get("AGENT_SIDECAR_MODE") == "true"
        self._sidecar_map: dict[str, dict] = {}

        if self._sidecar_mode:
            import json as _json
            self._sidecar_map = _json.loads(
                os.environ.get("AGENT_SIDECAR_MAP", "{}"),
            )
            logger.info(
                "Sidecar mode: %d agents pre-started", len(self._sidecar_map),
            )
        else:
            from .process_launcher import ProcessLauncher
            self.launcher = ProcessLauncher()
        self.sse = ContainerSSEBridge(
            execution_round_id=self.execution_round_id,
            tenant_id=self.tenant_id,
            project_id=self.project_id,
            redis_url=os.environ.get("REDIS_URL", ""),
        )
        self.executor = _A2AExecutor(sse=self.sse, execution_round_id=self.execution_round_id)
        # Wire dual-write so per-task lifecycle artifacts land in
        # AgentTaskItem (WorkSpace gantt source).
        self.executor._on_board_task_status_change = self._dual_write_board_task_status
        # Wire v117-B2 reconnect repush (method lives here, fires in the
        # executor's streaming-reconnect path).
        self.executor._repush_pending_on_reconnect = (
            self._v117_repush_pending_on_reconnect
        )

        self._agent_instances: dict[str, Any] = {}

        # v126 T7: agent_id → workspace repo path for plan-critique cwd.
        # Initialized empty; population deferred to follow-up (inst has
        # no direct repo_name attr — derivation needs template lookup
        # via _repo_layout). Until populated, _agent_workspace_path()
        # falls back to "/workspace" which is safe for critic reads.
        self._agent_repo_map: dict[str, str] = {}

        # Cumulative token usage across all agents
        self._cumulative_usage: dict[str, float] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_cost_usd": 0.0,
            "num_turns": 0,
        }

        # --- API Client: for fetching data from Django backend ---
        from .api_client import HiveCoreAPIClient

        backend_url = config.get(
            "backend_api_url",
            os.environ.get("BACKEND_API_URL", ""),
        )
        auth_token = config.get(
            "backend_auth_token",
            os.environ.get("BACKEND_AUTH_TOKEN", ""),
        )
        self.api_client = HiveCoreAPIClient(
            base_url=backend_url,
            auth_token=auth_token,
        ) if backend_url else None
        # Topology events also need to land in the backend ingest endpoint
        # so ExecutionTopologyView can serve them post-round. SSEBridge owns
        # ``on_topology_init`` / ``on_topology_update`` and uses this
        # client to dual-write the snapshot. Set it AFTER api_client is
        # initialized.
        self.sse.api_client = self.api_client

        # --- TaskBoard: project-level task board visible to all agents ---
        from hivecore_core.ones.task_board import (
            AgentTaskBoard,
            ProjectTaskBoard,
            TaskItem,
            TaskItemStatus,
        )
        from hivecore_core.ones.intent import AcceptanceCriteria

        self.task_board = ProjectTaskBoard(project_id=self.project_id)
        self.task_board.set_acceptance_criteria(AcceptanceCriteria(
            description=self.requirement[:500],
            metrics={"quality": 0.9, "completion": 0.9},
        ))

        # Shared directory for inter-agent communication
        self._shared_dir = "/workspace/shared"

        # Subtask → requirement mapping (populated after B.5 expansion)
        # Key: subtask node_id, Value: set of requirement node_ids
        self._subtask_to_reqs: dict[str, set[str]] = {}
        # Requirement → subtask mapping (reverse index)
        self._req_to_subtasks: dict[str, set[str]] = {}

        # Known requirement IDs — for change detection during execution
        self._known_requirement_ids: set[str] = set()
        # Conversation ID — resolved from project during Phase A-1
        self._conversation_id: str | int = ""

        # v115-2a: task-level retry tracking
        self._task_retry_counts: dict[tuple[str, str], int] = {}
        # v115-2b: failures after retry exhaustion (for next-round plan)
        self._task_failures: list[dict] = []
        # v115-2b: bridge state — failures from last acceptance to next
        # consensus R1 plan prompt; consumed once injected
        self._last_accept_prior_failures: list[dict] = []
        # v115-2a: cache of dispatched task dicts for redispatch on retry
        # Key: (agent_id, task_id), Value: original task dict sent to agent
        self._task_dispatch_cache: dict[tuple[str, str], dict] = {}

        # v116-4a: startup grace period reference timestamp
        # Used by _supervisor_loop/_escalate_post_verify to skip probes during
        # the first 5min when agents are still booting (v115 saw 18x false ESC)
        self._eci_start_ts = time.time()

        # Reports from prepare_agent_home keyed by agent_id (P-G.2 D8).
        # Lifetime: per orchestrator-instance, NOT per-round. Written by
        # Phase A-1.6 (baked baseline, before the round loop) and merged
        # by Phase B.2-skills (after Manager consensus, dynamic skills);
        # read by B.7b at every round completion. The orchestrator
        # instance handles one project end-to-end, so the same snapshot
        # appears in every round's `skill_install_report` field —
        # intentional: operators see the project-wide skill state, not
        # a stale-vs-fresh distinction.
        self._skill_install_reports: dict[str, dict] = {}

        # P-G.4 Task 7: outcome of the user-consent gate.
        # ``_approved_skills`` is the final union (auto_install ∪ user's
        # final_skills). ``_rejected_skills_for_round`` is whatever the
        # user said no to (or what we auto-rejected on timeout).
        # ``_round_seq`` is bumped by ``_execute_fix_round`` so fix-round
        # proposals get a distinct sequence id.
        #
        # P-G.5 Task 8: outcome of the auto-create branch. Skills minted
        # by skillscreator in this round land in
        # ``_created_skills_for_round`` (names only); failures are
        # captured in ``_failed_create_skills_for_round`` as
        # ``[{name, reason}, ...]`` for the round report.
        self._approved_skills: list[str] = []
        self._rejected_skills_for_round: list[str] = []
        self._created_skills_for_round: list[str] = []
        self._failed_create_skills_for_round: list[dict] = []
        self._round_seq: int = 0
        # Roadmap §3.3 G3 adoption-hook: per-round {agent_id: [skill_name, ...]}
        # populated by ``_split_skill_sources`` consumer; consumed by the
        # adoption-record writer at round end.
        self._round_skill_assignments: dict[str, list[str]] = {}

    def _accumulate_usage(
        self, usage: dict, model: str = "",
    ) -> None:
        """Accumulate agent usage data and emit a progress event with totals.

        If the incoming usage lacks ``total_cost_usd``, we calculate it
        from input/output tokens using the model pricing table.  We also
        count each call as one turn if ``num_turns`` is not provided.

        Args:
            usage: Token usage dict from ClaudeRunner.
            model: Model name for pricing lookup. Defaults to the
                sandbox model (SANDBOX_CLAUDE_CODE_MODEL).
        """
        if not usage:
            return

        # Accumulate raw counters
        for k, v in usage.items():
            if isinstance(v, (int, float)):
                self._cumulative_usage[k] = (
                    self._cumulative_usage.get(k, 0) + v
                )

        # Calculate cost from tokens if not already provided
        inp = int(usage.get("input_tokens", 0))
        out = int(usage.get("output_tokens", 0))
        cache_read = int(usage.get("cache_read_input_tokens", 0))
        cache_write = int(usage.get("cache_creation_input_tokens", 0))
        if (inp or out or cache_read or cache_write) and not usage.get("total_cost_usd"):
            try:
                from agentscope.observability._pricing import calculate_cost

                model_name = model or os.environ.get(
                    "SANDBOX_CLAUDE_CODE_MODEL",
                    os.environ.get("CLAUDE_CODE_MODEL", ""),
                )
                cost_cny = calculate_cost(
                    inp, out, model_name,
                    cache_read_tokens=cache_read,
                    cache_write_tokens=cache_write,
                )
                self._cumulative_usage["total_cost_usd"] = (
                    self._cumulative_usage.get("total_cost_usd", 0)
                    + cost_cny
                )
            except Exception:
                pass

        # Count turns: use provided num_turns, or count as 1 call
        turns = int(usage.get("num_turns", 0))
        if not turns and (inp or out):
            turns = 1
        if turns:
            self._cumulative_usage["num_turns"] = (
                self._cumulative_usage.get("num_turns", 0) + turns
            )

        total_tokens = int(
            self._cumulative_usage.get("input_tokens", 0)
            + self._cumulative_usage.get("output_tokens", 0)
        )
        self.sse.on_progress(
            phase="usage_update",
            total_tokens=total_tokens,
            total_cost_usd=self._cumulative_usage.get("total_cost_usd", 0),
            total_llm_calls=int(
                self._cumulative_usage.get("num_turns", 0)
            ),
        )

    async def _redispatch_task_v115(
        self, agent_id: str, task_id: str,
    ) -> None:
        """v115-2a: re-send a task after retry backoff via push_tasks_to_agent.

        Looks up the agent URL from ``self._agent_instances`` and the original
        task payload from ``self._task_dispatch_cache``, then re-pushes via
        the standard taskboard dispatch path.

        Args:
            agent_id (`str`):
                The agent role ID that owns the task.
            task_id (`str`):
                The board task ID to retry.
        """
        inst = self._agent_instances.get(agent_id)
        if not inst:
            logger.warning(
                "[v115-2a] redispatch %s/%s: no agent instance found, skip",
                agent_id, task_id,
            )
            return
        agent_url = getattr(inst, "url", None)
        if not agent_url:
            logger.warning(
                "[v115-2a] redispatch %s/%s: agent instance has no URL, skip",
                agent_id, task_id,
            )
            return
        task_dict = self._task_dispatch_cache.get((agent_id, task_id))
        if not task_dict:
            logger.warning(
                "[v115-2a] redispatch %s/%s: task payload not in cache "
                "(task built before cache was populated?), skip",
                agent_id, task_id,
            )
            return
        # v140 — force-reset status to "pending" before re-pushing.
        # Original cached `status` may be "blocked" (set at consensus
        # time when cross-agent deps existed).  Those deps were
        # unblocked later via PATCH /taskboard/tasks/{id} which only
        # touches the a2a server's board, not this orchestrator
        # cache.  Re-pushing the stale "blocked" status causes the
        # a2a server's upsert (taskboard_routes:208 board.tasks[id]
        # = item) to overwrite the unblocked state, leaving the
        # frontend agent forever "Waiting for 1 blocked task(s)".
        # Round 335 v139 home-content RCA: 12+ min frontend deadlock
        # after Circuit breaker KILL → redispatch → status flipped
        # back to blocked.  Reset is unconditional because by the
        # time a task fails and qualifies for retry, all of its
        # original cross-agent deps are necessarily satisfied (the
        # task already ran once → it was unblocked).
        task_dict = {**task_dict, "status": "pending"}
        try:
            result = await self.executor.push_tasks_to_agent(
                agent_url, [task_dict],
            )
            if result is not None:
                logger.info(
                    "[v115-2a] redispatched task %s/%s to %s",
                    agent_id, task_id, agent_url,
                )
            else:
                logger.warning(
                    "[v115-2a] push_tasks_to_agent returned None for "
                    "%s/%s (agent may be unreachable)",
                    agent_id, task_id,
                )
        except Exception as _e:
            logger.warning(
                "[v115-2a] push_tasks_to_agent raised for %s/%s: %s",
                agent_id, task_id, _e,
            )

    async def _invoke_agent_for_plan(
        self,
        agent_id: str,
        planner_prompt: str,
        timeout: float = 300.0,
    ) -> str:
        """v126 T7: request a plan JSON from an agent without real edit.

        Pushes a synthetic task tagged `plan-critique-plan-only` to the
        agent's taskboard. Agent is expected (per SECTION_PLAN_CRITIQUE)
        to return only a JSON block and not invoke edit/write/bash.

        Returns the agent's text response, or empty string on timeout /
        failure. Caller parses via parse_planner_output.
        """
        import time
        inst = self._agent_instances.get(agent_id)
        if not inst:
            return ""
        # v126 T7 fix: task_id uses `-` not `/` — the A2A sidecar routes
        # `/taskboard/tasks/{task_id}` with a single path segment; embedding
        # slashes makes the URL `/taskboard/tasks/plan-critique/<agent>/<ts>`
        # which has 3 extra segments → FastAPI returns 405, the poll loop
        # times out 300s, and every critique degrades to force_pass.
        # Round 157 logged 245 × 405 before being killed.
        synthetic_task = {
            "task_id": f"plan-critique-{agent_id}-{int(time.monotonic()*1000)}",
            "description": planner_prompt,
            "status": "pending",
            "metadata": {
                "plan_critique_plan_only": "true",
                "skip_plan_critique": "true",  # don't recursively gate
            },
        }
        # Push + poll a dedicated "plan reply" channel; for MVP we reuse
        # the existing executor.push_tasks_to_agent and poll the task
        # board for the completed synthetic task's output.
        board = await self.executor.push_tasks_to_agent(
            inst.url, [synthetic_task],
        )
        if board is None:
            return ""
        # v119.16 — wake the sidecar's board_loop via A2A streaming.
        # push_tasks_to_agent only POSTs to /tasks; the sidecar's
        # execute() is invoked only on incoming A2A messages.  Without
        # this wake, the synthetic task sits pending forever and
        # _await_plan_reply times out (round 165 RCA).
        # Background task so we can poll concurrently — the streaming
        # call returns when the sidecar has drained the board (which
        # includes the synthetic task we just pushed).
        import asyncio as _asyncio
        _asyncio.create_task(self.executor.execute_board(
            agent_url=inst.url,
            agent_role=agent_id,
            context=(
                "Plan-critique synthetic task pushed to your board. "
                "Run it via the standard board flow."
            ),
            agent_id=agent_id,
        ))
        return await self._await_plan_reply(
            agent_id=agent_id,
            task_id=synthetic_task["task_id"],
            timeout=timeout,
        )

    async def _invoke_agent_for_critic(
        self,
        agent_id: str,
        critic_prompt: str,
        timeout: float = 300.0,
    ) -> str:
        """Push a critic synthetic task to the agent sidecar.

        Mirrors `_invoke_agent_for_plan` but uses metadata
        ``plan_critique_critic="true"`` so the sidecar routes to
        ``_handle_critic_query`` (read-only critic prompt).

        .. warning::
            Requires sidecar Task 3 (``_handle_critic_query``) to be
            deployed. If called before Task 3 lands, the sidecar's
            default task handler will execute the critic prompt as a
            normal work task (writing files, running build, etc.) —
            a destructive no-op. Verify sidecar bundle includes Task 3
            before calling.

        The sidecar runs the critic ClaudeRunner in its own working
        directory — same cwd as the worker agent — so the critic sees
        the same files as the agent it is critiquing. This avoids the
        path-mismatch counterexample loop documented in
        docs/superpowers/specs/2026-04-26-critic-in-sidecar-design.md.

        Args:
            agent_id: Target agent (e.g. "Agent-323-1-2cc959").
            critic_prompt: Output of ``build_critic_prompt``.
            timeout: Poll deadline in seconds.

        Returns:
            Sidecar's text response, or "" on missing agent / timeout.
        """
        import uuid
        inst = self._agent_instances.get(agent_id)
        if not inst:
            return ""
        synthetic_task = {
            "task_id": (
                f"plan-critique-critic-{agent_id}-"
                f"{uuid.uuid4().hex[:12]}"
            ),
            "description": critic_prompt,
            "status": "pending",
            "metadata": {
                "plan_critique_critic": "true",
                "skip_plan_critique": "true",  # prevent recursion
            },
        }
        board = await self.executor.push_tasks_to_agent(
            inst.url, [synthetic_task],
        )
        if board is None:
            return ""
        # Wake the sidecar's board loop (mirrors _invoke_agent_for_plan)
        import asyncio as _asyncio
        _asyncio.create_task(self.executor.execute_board(
            agent_url=inst.url,
            agent_role=agent_id,
            context=(
                "Plan-critique critic synthetic task pushed to your "
                "board. Run it via the standard board flow."
            ),
            agent_id=agent_id,
        ))
        return await self._await_plan_reply(
            agent_id=agent_id,
            task_id=synthetic_task["task_id"],
            timeout=timeout,
        )

    async def _await_plan_reply(
        self,
        agent_id: str,
        task_id: str,
        timeout: float = 300.0,
    ) -> str:
        """MVP: poll the agent's taskboard until the synthetic plan task
        transitions to success; return its `output` text.
        """
        import time as _time
        import asyncio
        deadline = _time.monotonic() + timeout
        inst = self._agent_instances.get(agent_id)
        if not inst:
            return ""
        # sidecar 只暴露 GET /taskboard (整板) + PATCH /taskboard/tasks/{id}
        # 没有 GET /taskboard/tasks/{id};早先的 GET 单任务路径在每次
        # 轮询都拿到 405 Method Not Allowed,deadline 前永远等不到状态
        # 翻转,plan-critique 每个 subtask 干等 timeout 秒后 force_pass。
        # round 797 因此卡 5h+。改成 GET 整板再本地按 task_id 过滤。
        while _time.monotonic() < deadline:
            try:
                client = await self.executor._get_http_client(inst.url)
                resp = await client.get(f"{inst.url}/taskboard")
                if resp.status_code == 200:
                    body = resp.json()
                    task = next(
                        (
                            t for t in body.get("tasks", [])
                            if t.get("task_id") == task_id
                        ),
                        None,
                    )
                    if task is not None:
                        status = task.get("status")
                        if status in ("success", "completed"):
                            return task.get("output", "") or ""
                        if status == "failed":
                            return ""
            except Exception:
                pass
            await asyncio.sleep(2.0)
        logger.warning("[v126 T7] plan reply timeout for %s/%s", agent_id, task_id)
        return ""

    async def _v117_repush_pending_on_reconnect(
        self,
        *,
        agent_id: str,
        agent_url: str,
        agent_role: str | None = None,
    ) -> int:
        """v117-B2: after A2A streaming reconnect, re-push any tasks we
        dispatched to this agent that haven't returned success yet.

        Relies on v115-2a's _task_dispatch_cache with key = (agent_id, task_id)
        and push_tasks_to_agent upsert semantics.

        agent_role is optional and used only for the log message clarity.

        Args:
            agent_id (`str`):
                The unique agent identifier (e.g. ``"Agent-335-1-e0e4f9"``).
                Must match the key used when the task was dispatched into
                ``_task_dispatch_cache``.
            agent_url (`str`):
                The A2A endpoint URL for the agent.
            agent_role (`str | None`, optional):
                Human-readable role label (e.g. ``"前端开发"``).  Used only
                in log messages for clarity; does not affect cache lookup.

        Returns:
            `int`:
                Number of tasks re-pushed.
        """
        cache = getattr(self, "_task_dispatch_cache", None)
        if not cache:
            return 0
        pending = []
        for key, task in cache.items():
            if not isinstance(key, tuple) or len(key) != 2:
                continue
            cached_agent_id, _task_id = key
            if cached_agent_id != agent_id:
                continue
            # Skip tasks we've confirmed completed
            if isinstance(task, dict) and task.get("status") == "completed":
                continue
            pending.append(task)
        if not pending:
            return 0
        try:
            await self.executor.push_tasks_to_agent(agent_url, pending)
            logger.info(
                "[v117-B2] reconnect: re-pushed %d pending task(s) to %s (role=%s)",
                len(pending), agent_id, agent_role or "?",
            )
            return len(pending)
        except Exception as exc:  # pylint: disable=broad-except
            logger.warning(
                "[v117-B2] reconnect re-push failed for %s (role=%s): %r",
                agent_id, agent_role or "?", exc,
            )
            return 0

    def _record_task_failure(
        self, agent_id: str, task_id: str, stderr_tail: str | None,
    ) -> None:
        """v115-2b + v116-4b: record task failure after retries exhausted.

        Captured here and consumed by next acceptance round to write
        acceptance['prior_failures'] for consensus R1 plan prompt.

        v116-4b: reverse-lookup affected_req_ids from task graph / dispatch
        cache so next-round LLM plan knows which requirements are impacted.

        Args:
            agent_id (`str`):
                The agent role/id that owns the failed task.
            task_id (`str`):
                The board task id that failed.
            stderr_tail (`str | None`):
                Last error text from the task failure (truncated to 500 chars).
        """
        # v116-4b: reverse-lookup affected_req_ids
        affected_req_ids: list[str] = []
        try:
            # Strategy 1: requirement_task_map from watcher context
            # (req_id → [task_id, ...]), invert to find req for this task
            watcher_ctx = getattr(self, "_watcher_ctx", None)
            if watcher_ctx is not None:
                req_task_map: dict = getattr(
                    watcher_ctx, "requirement_task_map", {}
                ) or {}
                for rid, tids in req_task_map.items():
                    if task_id in tids:
                        affected_req_ids.append(rid)

            # Strategy 2: dispatch cache — task_dict.metadata.parent_requirement_id
            if not affected_req_ids:
                cache = getattr(self, "_task_dispatch_cache", None) or {}
                task_dict = cache.get((agent_id, task_id)) or {}
                meta = task_dict.get("metadata", {}) or {}
                rid = meta.get("parent_requirement_id", "")
                if rid:
                    affected_req_ids = [rid]

            # Strategy 3: scan task graph nodes for any other node formats
            if not affected_req_ids:
                graph = (
                    getattr(self, "_task_graph_data", None)
                    or getattr(self, "_task_graph", None)
                    or {}
                )
                nodes = graph.get("nodes") if isinstance(graph, dict) else []
                if isinstance(nodes, list):
                    for node in nodes:
                        if not isinstance(node, dict):
                            continue
                        nid = node.get("node_id", "")
                        if nid != task_id and not nid.endswith(task_id):
                            continue
                        node_aids = (
                            node.get("assigned_agent_ids")
                            or node.get("agent_ids")
                            or []
                        )
                        if agent_id not in node_aids:
                            continue
                        for key in ("req_ids", "requirement_ids"):
                            val = node.get(key)
                            if val:
                                affected_req_ids = list(val)
                                break
                        if not affected_req_ids:
                            meta2 = node.get("metadata", {}) or {}
                            rid2 = meta2.get("parent_requirement_id", "")
                            if rid2:
                                affected_req_ids = [rid2]
                        if affected_req_ids:
                            break
        except Exception as _e:
            logger.debug("[v116-4b] req lookup err for %s/%s: %s",
                         agent_id, task_id, _e)

        failure = {
            "agent_id": agent_id,
            "task_id": task_id,
            "last_error": (stderr_tail or "")[:500],
            "attempts": _V115_MAX_RETRIES + 1,
            "affected_req_ids": affected_req_ids,  # v116-4b
        }
        self._task_failures.append(failure)
        logger.warning(
            "[v115-2b+v116-4b] task %s/%s exhausted retries, recorded "
            "(affected_reqs=%d, total=%d)",
            agent_id, task_id, len(affected_req_ids), len(self._task_failures),
        )

    # ------------------------------------------------------------------
    # Phase A-1: Fetch project data via API + AA analysis
    # ------------------------------------------------------------------

    async def _fetch_and_plan(self) -> tuple[dict, list[dict], dict]:
        """Fetch project data from Django API and build TaskGraph.

        Replaces the Celery-side ``_build_graph_and_configs()``: all AA
        analysis (requirement parsing, agent selection, graph construction)
        happens inside the container.

        Returns:
            Tuple of (graph_data, agent_configs, llm_config).

        Raises:
            RuntimeError: If API client is not configured or fetch fails.
        """
        if not self.api_client:
            raise RuntimeError(
                "API client not configured — cannot fetch project data. "
                "Set backend_api_url in config or BACKEND_API_URL env var."
            )

        self.sse.on_progress(
            phase="planning",
            message="Fetching project data from backend...",
        )

        # 1. Fetch execution round to get project_id + requirement
        round_data = await self.api_client.get_execution_round(
            self.execution_round_id
        )
        project_id = round_data.get("project")
        self.project_id = str(project_id) if project_id else self.project_id
        self.requirement = round_data.get("requirement_text", "") or self.requirement
        options = round_data.get("options") or {}
        self.max_rounds = options.get("max_rounds", self.max_rounds)
        self.skip_acceptance = options.get("skip_validation", self.skip_acceptance)

        # 2. Fetch project details
        project_data = await self.api_client.get_project(self.project_id)
        main_conv = project_data.get("main_conversation")
        self._conversation_id = (
            main_conv.get("id") if isinstance(main_conv, dict)
            else main_conv or ""
        )
        artifact_type = project_data.get("artifact_type", "")
        deployment_topology = project_data.get("deployment_topology", "")
        deliverables = project_data.get("deliverables", [])
        project_description = project_data.get("description", "")

        # Store in config for downstream phases (acceptance, etc.)
        self.config["artifact_type"] = artifact_type
        self.config["deployment_topology"] = deployment_topology
        self.config["deliverables"] = deliverables

        # 3. Fetch requirements
        requirements_data: list[dict] = []
        if self._conversation_id:
            requirements_data = await self.api_client.get_requirements(
                self._conversation_id
            )
        self._known_requirement_ids = {
            str(r["id"]) for r in requirements_data
        }
        self._requirements_data = requirements_data

        # 4. Fetch team members
        team_members = await self.api_client.get_team_members(
            self.project_id
        )

        # peer-comm push bootstrap moved to run() — waits for agent_configs
        # which holds canonical role enum ("code-backend") from
        # _build_graph_from_api_data. team_members.role is display-name only
        # (e.g. "后端开发" / "前端开发") and cannot be used for owner matching.

        # 5. Fetch files + design sessions (for reference materials)
        project_files = await self.api_client.get_project_files(
            self.project_id
        )
        design_sessions = await self.api_client.get_design_sessions(
            self.project_id
        )
        self.config["project_files"] = project_files
        self.config["design_sessions"] = design_sessions

        logger.info(
            "Fetched project data: %d requirements, %d team members, "
            "%d files, %d design sessions",
            len(requirements_data),
            len(team_members),
            len(project_files),
            len(design_sessions),
        )

        self.sse.on_progress(
            phase="planning",
            message=(
                f"Analyzing {len(requirements_data)} requirements "
                f"with {len(team_members)} agents..."
            ),
        )

        # 6. Build IntentRequest from API data (no Django ORM needed)
        graph_data, agent_configs = self._build_graph_from_api_data(
            requirements_data=requirements_data,
            team_members=team_members,
            project_description=project_description,
            artifact_type=artifact_type,
            deployment_topology=deployment_topology,
        )

        # 7. LLM config from env (already available in container)
        llm_config = self.config.get("llm_config", {})
        if not llm_config:
            llm_config = {
                "anthropic_api_key": os.environ.get("ANTHROPIC_API_KEY", ""),
                "anthropic_base_url": os.environ.get("ANTHROPIC_BASE_URL", ""),
                "anthropic_auth_token": os.environ.get("ANTHROPIC_AUTH_TOKEN", ""),
                "model": os.environ.get("CLAUDE_CODE_MODEL", ""),
            }

        total_nodes = len(graph_data.get("nodes", []))
        self.sse.on_progress(
            phase="planning",
            message=(
                f"Task graph built: {total_nodes} task(s), "
                f"{len(agent_configs)} agent(s)"
            ),
            total_tasks=total_nodes,
        )

        return graph_data, agent_configs, llm_config

    def _write_empty_api_spec(self, spec_path) -> None:
        """Atomically write an empty ``{"paths": {}}`` api_spec skeleton.

        Args:
            spec_path (`pathlib.Path`):
                Destination path for the api_spec.json file. Its parent
                directory is assumed to already exist.

        Returns:
            `None`
        """
        import json as _json

        try:
            tmp = spec_path.with_suffix(".json.tmp")
            tmp.write_text(
                _json.dumps({"paths": {}}, indent=2, ensure_ascii=False)
            )
            tmp.replace(spec_path)
            logger.info(
                "[bootstrap] wrote empty api_spec skeleton at %s", spec_path,
            )
        except Exception as exc:
            logger.warning(
                "[bootstrap] failed to write empty api_spec.json: %s", exc,
            )

    async def _generate_and_persist_contract(
        self,
        requirements: list[dict],
        agent_configs: list[dict],
    ) -> None:
        """Bootstrap initial /workspace/shared/contracts/api_spec.json.

        Invokes ArchitectAgent on the requirements list to produce a structured
        api_endpoints JSON, then renders it to disk with every endpoint marked
        status='claimed' and owner=<first backend agent_id>.

        Owner is matched against the canonical template enum ("code-backend")
        found in agent_configs[*].template — NOT agent_configs[*].role (which
        is _agent_id_to_role(agent_id), a stripped lowercased id, not a canonical
        enum). agent_configs is available after _build_graph_from_api_data,
        which is why this bootstrap is called from run() not _fetch_and_plan.

        Always writes a file (empty {"paths":{}} fallback) so downstream
        fatal_files checks treat every project uniformly. Any failure is
        silent (logger.warning) and does not break the run.
        """
        import json as _json
        from pathlib import Path as _Path

        spec_path = _Path(
            self._shared_dir or "/workspace/shared"
        ) / "contracts" / "api_spec.json"
        try:
            spec_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning(
                "[bootstrap] cannot create contracts dir %s: %s",
                spec_path.parent, exc,
            )
            return  # silent skip

        # Skip endpoint seeding entirely when the plan produced no
        # code-backend agent (pure doc / content / frontend-only projects).
        # Seeding endpoints owned by a phantom 'backend-agent' that never
        # runs /verify strands every endpoint at status='claimed', which the
        # peer-comm gate then reads as an unverified backend → api_score 0 →
        # the round can never clear the 0.9 threshold. Writing an empty
        # skeleton lets acceptance take the no-api weighting branch instead.
        # Done before the ArchitectAgent call to save a pointless LLM round.
        has_backend_agent = any(
            c.get("template") == "code-backend" for c in agent_configs
        )
        if not has_backend_agent:
            logger.info(
                "[bootstrap] no code-backend agent in agent_configs "
                "(size=%d) — skipping endpoint seeding, writing empty "
                "skeleton",
                len(agent_configs),
            )
            self._write_empty_api_spec(spec_path)
            return

        api_endpoints: list[dict] = []
        try:
            # Lazy imports — only execute if bootstrap reached
            from hivecore_core.ones.architect_agent import ArchitectAgent
            from hivecore_core.ones.memory import MemoryPool
            from agentscope.model._anthropic_model import AnthropicChatModel

            llm_cfg = self.config.get("llm_config", {}) or {}
            model = AnthropicChatModel(
                model_name=llm_cfg.get("model", "qwen3-coder-next"),
                api_key=llm_cfg.get("anthropic_api_key", ""),
                stream=False,
                client_args={
                    "base_url": llm_cfg.get("anthropic_base_url", ""),
                } if llm_cfg.get("anthropic_base_url") else None,
            )
            memory_pool = MemoryPool()
            architect = ArchitectAgent(
                model=model,
                memory_pool=memory_pool,
                project_id=self.project_id,
            )
            msg = await architect.generate_contract(requirements)
            contract = ((getattr(msg, "metadata", None) or {}).get("contract")) or {}
            api_endpoints = contract.get("api_endpoints", []) or []
            logger.info(
                "[bootstrap] architect produced %d endpoints",
                len(api_endpoints),
            )
        except Exception as exc:
            logger.warning(
                "[bootstrap] architect invocation failed — writing empty "
                "skeleton: %s", exc,
            )
            api_endpoints = []

        # Pick backend agent_id from canonical template enum in agent_configs.
        # `template` holds the canonical role enum ("code-backend" /
        # "code-frontend" / "design" / "qa" / "test") copied from
        # team_members.template in _build_graph_from_api_data. It is distinct
        # from the `role` field, which is _agent_id_to_role(agent_id) — i.e.
        # the lowercased agent_id stripped of suffixes, not a canonical enum.
        backend_agent_id = next(
            (
                c.get("agent_id")
                for c in agent_configs
                if c.get("template") == "code-backend" and c.get("agent_id")
            ),
            "backend-agent",  # fallback when plan produced no code-backend template
        )
        if backend_agent_id == "backend-agent":
            logger.warning(
                "[bootstrap] no code-backend template found in agent_configs "
                "(size=%d) — using literal fallback 'backend-agent'",
                len(agent_configs),
            )

        # v134 layer-2: resolve schema name refs ("MemberCreate" / "Member")
        # against architect's data_models so the spec carries inline field
        # definitions.  Frontend agents and contract-check can then read
        # response field names directly off api_spec.json without needing
        # to hunt through data_models or a separate schemas registry.
        # Falls back to the raw value if it's already inline (a list/dict)
        # or if the name is not in data_models.
        data_models = contract.get("data_models") or []
        model_lookup: dict[str, list[dict]] = {}
        if isinstance(data_models, list):
            for m in data_models:
                if isinstance(m, dict):
                    name = m.get("name")
                    fields = m.get("fields")
                    if isinstance(name, str) and isinstance(fields, list):
                        model_lookup[name] = fields

        def _resolve_schema(value):
            # string → look up in data_models
            if isinstance(value, str):
                fields = model_lookup.get(value)
                if fields is not None:
                    return {"name": value, "fields": fields}
                return {"name": value, "fields": []}  # unknown ref
            # already inline (list of fields, or dict with fields key)
            if isinstance(value, (dict, list)):
                return value
            return None

        paths: dict = {}
        for ep in api_endpoints:
            if not isinstance(ep, dict):
                continue
            path = ep.get("path", "")
            if not path:
                continue
            methods = ep.get("methods") or ["GET"]
            method = methods[0] if methods else "GET"
            paths[path] = {
                "method": method,
                "description": ep.get("description", ""),
                "status": "claimed",
                "owner": backend_agent_id,
                "request_schema": _resolve_schema(ep.get("request_schema")),
                "response_schema": _resolve_schema(ep.get("response_schema")),
            }

        # Atomic write (always, even empty skeleton)
        try:
            tmp = spec_path.with_suffix(".json.tmp")
            tmp.write_text(
                _json.dumps({"paths": paths}, indent=2, ensure_ascii=False)
            )
            tmp.replace(spec_path)
            logger.info(
                "[bootstrap] seeded %d endpoints at %s (owner=%s)",
                len(paths), spec_path, backend_agent_id,
            )
        except Exception as exc:
            logger.warning(
                "[bootstrap] failed to write api_spec.json: %s", exc,
            )

    def _build_graph_from_api_data(
        self,
        requirements_data: list[dict],
        team_members: list[dict],
        project_description: str,
        artifact_type: str,
        deployment_topology: str = "",
    ) -> tuple[dict, list[dict]]:
        """Build TaskGraph and agent configs from API response data.

        Equivalent to ``hivecore_runner.build_task_graph_from_requirement``
        but operates on serialized dicts instead of Django ORM objects.

        Args:
            requirements_data: Requirements from API (id, content, type,
                delivery_standards).
            team_members: Team members from API (agent nested with
                id, name, agent_no, duty).
            project_description: Project description text.
            artifact_type: Project artifact type.
            deployment_topology: Project deployment topology
                (static/server/multi_service).

        Returns:
            Tuple of (graph_data dict, agent_configs list).
        """
        from hivecore_core.aa import Requirement as HiveCoreRequirement
        from hivecore_core.ones.intent import IntentRequest
        from hivecore_core.ones.task_graph import TaskGraphBuilder

        # --- Build IntentRequest from API data ---
        requirements: dict[str, HiveCoreRequirement] = {}
        utterance_parts: list[str] = []

        actionable = [
            r for r in requirements_data if r.get("type") == "requirement"
        ]
        constraints = [
            r for r in requirements_data
            if r.get("type") in ("constraint", "preference")
        ]

        for i, req in enumerate(actionable):
            req_id = f"req-{req['id']}"
            content = req.get("content", "")
            utterance_parts.append(f"{i + 1}. {content}")

            # v112: 按 delivery_standards 拆成 sub-req
            standards = req.get("delivery_standards", [])
            # v112 I1: tags 从 parent content 算一次，避免每 sub-req 重算
            parent_tags = self._infer_tags(content, artifact_type)
            split_reqs = _split_req_by_standards(req_id, content, standards)

            for sub_id, sub_content, sub_std_text in split_reqs:
                hc_req = HiveCoreRequirement(
                    tags=parent_tags,
                    domains=[],
                    notes=sub_content + (
                        f"\n\nDelivery standards: {sub_std_text}"
                        if sub_std_text else ""
                    ),
                )
                requirements[sub_id] = hc_req

        # Add constraints to utterance
        if constraints:
            utterance_parts.append("\nConstraints:")
            for c in constraints:
                utterance_parts.append(f"- {c.get('content', '')}")

        utterance = "\n".join(utterance_parts) or project_description or ""
        self.requirement = utterance  # Update for downstream

        intent = IntentRequest(
            user_id=f"project-{self.project_id}",
            utterance=utterance,
            project_id=self.project_id,
            notes=project_description or "",
            requirements=requirements,
        )

        # --- Register team members as candidates ---
        from hivecore_core.aa import (
            AgentCapabilities,
            AgentProfile,
            StaticScore,
        )
        from hivecore_core.ones.intent import AssistantOrchestrator
        from hivecore_core.ones import SystemRegistry

        # Role-based default tags: when agent duty/tags are poor,
        # infer capabilities from the agent's display name.
        # v124: extended to non-technical roles (content/product/ops/...).
        # Previously only 6 technical roles were covered — content
        # creator / product / operations agents fell back to
        # {"general", "developer"} and spawn_factory couldn't match
        # them to any requirement tag, causing consensus to dump all
        # real requirements onto frontend and fabricate fake
        # "code-support" tasks for the non-technical agent.
        _ROLE_TAG_MAP = {
            "前端": {"前端", "frontend", "React", "Vue", "CSS", "HTML",
                     "JavaScript", "TypeScript", "UI", "页面", "组件"},
            "后端": {"后端", "backend", "API", "数据库", "Node.js",
                     "Express", "服务端", "server", "接口"},
            "全栈": {"前端", "后端", "frontend", "backend", "fullstack"},
            "设计": {"设计", "UI", "UX", "界面", "交互", "原型"},
            "测试": {"测试", "QA", "自动化", "testing"},
            "运维": {"运维", "DevOps", "部署", "CI", "Docker"},
            "内容": {"内容", "content", "文案", "copywriting",
                     "editorial", "编辑", "创作"},
            "创作": {"内容", "content", "文案", "创作",
                     "copywriting", "editorial"},
            "产品": {"产品", "product", "PM", "需求", "规格"},
            "运营": {"运营", "operations", "ops", "增长", "growth"},
            "市场": {"市场", "营销", "marketing", "推广"},
            "法务": {"法务", "legal", "合规", "compliance"},
            "客服": {"客服", "support", "服务", "customer"},
            "分析": {"分析", "analytics", "数据", "data"},
            "策划": {"策划", "planning", "规划"},
            "调研": {"调研", "research", "用户研究"},
        }

        candidate_profiles: list[AgentProfile] = []
        _team_member_map: dict[str, dict] = {}  # agent_no -> tm data
        for tm in team_members:
            agent_data = tm.get("agent") or {}
            agent_no = agent_data.get("agent_no", "")
            agent_name = agent_data.get("name", "")
            duty = agent_data.get("duty", "")

            if not agent_no:
                continue

            _team_member_map[agent_no] = {
                "name": agent_name, "duty": duty,
            }

            # Start with duty-derived tags
            duty_tags = {
                t.strip() for t in duty.split(",") if t.strip()
            }

            # Enrich from agent name when duty tags are absent or
            # are generic placeholders like "负责本项目中...相关的需求"
            _is_generic = (
                not duty_tags
                or all(len(t) > 10 for t in duty_tags)  # sentence, not tag
            )
            if _is_generic:
                name_lower = agent_name.lower()
                for role_kw, role_tags in _ROLE_TAG_MAP.items():
                    if role_kw in name_lower:
                        duty_tags = role_tags
                        break
                if not duty_tags:
                    duty_tags = {"general", "developer"}

            candidate_profiles.append(AgentProfile(
                agent_id=agent_no,
                name=agent_name,
                static_score=StaticScore(
                    performance=0.5,
                    recognition=0.5,
                    brand_certified=0.0,
                    metaso_generated=(
                        1.0 if agent_no.startswith("metaso_") else 0.0
                    ),
                ),
                capabilities=AgentCapabilities(
                    tags=duty_tags,
                    description=duty or agent_name,
                ),
                is_cold_start=True,
                s_base=0.8,
            ))

        # --- Container-compatible spawn factory ---
        # When AA fit score is too low for all candidates, spawn_factory
        # generates a new AgentProfile with capabilities derived from
        # the requirement.  In the ECI container we cannot import
        # agentscope.agent; instead we pick the closest existing team
        # member and create a profile with enhanced capabilities.
        # v120-followup: weighted keyword sets for frontend/backend
        # disambiguation. Used when the original name-overlap scoring
        # leaves backend agents idle (round on project 491: 17 reqs ×
        # 4 sub-reqs all routed to frontend agent because req text
        # never literally said "后端"/"API" — it said "用户认证"/"录
        # 入功能" etc, which are implicit-backend tasks). New scorer:
        # assigns frontend/backend via these weighted sets, ties go to
        # backend (CRUD/auth/data are backend-by-default; frontend
        # mostly displays what backend produces).
        _FE_STRONG_KW = (
            "页面", "视图", "组件", "样式", "布局", "动画", "响应式",
            "tokens", "vue", "react", "vite", "html", "css", "tailwind",
            "scss", "screen", " page", " ui", "ux", "视觉", "界面",
            "交互", "图标", "海报", "banner", "封面", "轮播",
        )
        _BE_STRONG_KW = (
            "api", "接口", "端点", "endpoint", "rest", "graphql",
            "数据库", "存储", "保存", "持久化", "sqlite", "mysql",
            "postgres", "认证", "登录", "注册", "鉴权", "权限",
            "jwt", "token", "session", "加密", "查询", "查找", "搜索",
            "过滤", "分页", "filter", "pagination", "node.js", "express",
            "fastify", "nest", "koa", "fastapi", "flask", "django",
            "服务端", "后台", "逻辑", "校验", "validation", "计算",
            "统计", "排序", "导出", "下载", "上传", "录入", "管理",
            "crud",
        )

        def _classify_req_template(req_text: str) -> str:
            """Pick preferred template for a requirement by keyword score.

            Returns 'code-frontend' or 'code-backend'.  Tie/no-signal
            defaults to 'code-backend' so a backend agent always gets
            spawned when present in the team (round 491 fail mode:
            backend stayed idle because req descriptions were generic).
            """
            t = (req_text or "").lower()
            fe = sum(1 for kw in _FE_STRONG_KW if kw in t)
            be = sum(1 for kw in _BE_STRONG_KW if kw in t)
            if fe > be:
                return "code-frontend"
            return "code-backend"

        def _agent_implied_template(name: str, duty: str) -> str:
            """Infer template from agent name/duty (DB template not
            propagated through API).  Cheap heuristic.
            """
            blob = f"{name} {duty}".lower()
            if any(kw in blob for kw in (
                "后端", "backend", "服务端", "api", "server",
            )):
                return "code-backend"
            if any(kw in blob for kw in (
                "前端", "frontend", "ui ", "界面", "客户端", "client",
            )):
                return "code-frontend"
            if any(kw in blob for kw in ("设计", "design", "ui设计")):
                return "design"
            return ""

        # Pre-compute implied template per team member once.
        _aid_to_template: dict[str, str] = {
            aid: _agent_implied_template(
                tm.get("name", ""), tm.get("duty", ""),
            )
            for aid, tm in _team_member_map.items()
        }

        def _container_spawn_factory(
            requirement: "Requirement", utterance: str,
        ) -> tuple[AgentProfile, None]:
            """Spawn a virtual agent profile for the container."""
            # Derive tags from requirement
            req_text = requirement.notes or ""
            req_tags = set(requirement.tags) if requirement.tags else set()
            inferred = self._infer_tags(req_text)
            req_tags.update(inferred)

            # v120-followup: template-based routing first.  If the
            # team has both code-frontend and code-backend agents,
            # classify the requirement by keyword and prefer the
            # matching template before falling back to name overlap.
            best_aid = ""
            templates_present = set(_aid_to_template.values())
            if (
                "code-frontend" in templates_present
                and "code-backend" in templates_present
            ):
                preferred = _classify_req_template(req_text)
                # Pick first agent matching the preferred template.
                for aid, tmpl in _aid_to_template.items():
                    if tmpl == preferred:
                        best_aid = aid
                        break

            # Fallback (no template signal, or template not matched):
            # original keyword-overlap scoring.
            if not best_aid:
                best_score = -1
                for aid, tm_info in _team_member_map.items():
                    name_lower = tm_info["name"].lower()
                    score = 0
                    for tag in req_tags:
                        if tag.lower() in name_lower:
                            score += 1
                    # Also check role keywords
                    for role_kw, _ in _ROLE_TAG_MAP.items():
                        if role_kw in name_lower and role_kw in req_text:
                            score += 3
                    if score > best_score:
                        best_score = score
                        best_aid = aid

            # Fallback to first team member
            if not best_aid and _team_member_map:
                best_aid = next(iter(_team_member_map))

            tm_info = _team_member_map.get(best_aid, {})
            profile = AgentProfile(
                agent_id=best_aid,
                name=tm_info.get("name", "Developer"),
                static_score=StaticScore(),
                capabilities=AgentCapabilities(
                    tags=req_tags,
                    description=req_text,
                ),
                is_cold_start=False,
                s_base=0.8,
            )
            logger.info(
                "Container spawn: mapped requirement to %s (%s) "
                "with %d tags",
                best_aid, tm_info.get("name", "?"), len(req_tags),
            )
            return profile, None

        orchestrator = AssistantOrchestrator(
            system_registry=SystemRegistry(),
            spawn_factory=_container_spawn_factory,
            enable_multi_agent=True,
        )
        orchestrator.register_candidates(candidate_profiles)

        logger.info(
            "Registered %d candidates for %d requirements",
            len(orchestrator._candidates),
            len(requirements),
        )

        # --- AA strategy planning ---
        from hivecore_core.ones.intent import AcceptanceCriteria

        acceptance = AcceptanceCriteria(
            description=utterance[:500],
            metrics={"quality": 0.9, "completion": 0.9},
        )

        try:
            plan = orchestrator.plan_strategy(
                intent=intent,
                acceptance=acceptance,
            )
            logger.info(
                "AA plan: rankings=%d, team_selections=%d, edges=%d",
                len(plan.rankings),
                len(plan.team_selections),
                len(plan.edges),
            )
        except Exception as e:
            import traceback
            logger.warning(
                "AA plan_strategy failed: %s, using fallback\n%s",
                e, traceback.format_exc(),
            )
            plan = self._fallback_assignment(intent, team_members)

        # --- Build TaskGraph ---
        builder = TaskGraphBuilder()
        edges = plan.edges
        graph = builder.build(
            requirements=plan.requirement_map,
            rankings=plan.rankings,
            edges=edges,
            team_selections=plan.team_selections,
        )

        # --- Serialize to graph_data ---
        # Build agent_no → display_name mapping
        name_map = {}
        for tm in team_members:
            agent_data = tm.get("agent") or {}
            if agent_data.get("agent_no"):
                name_map[agent_data["agent_no"]] = agent_data.get("name", "")

        nodes_data = []
        node_dependencies: dict[str, list[str]] = {}
        for node in graph.nodes():
            raw_agent_id = node.assigned_agent_id or ""
            agent_name = (
                (node.metadata.get("agent_name") if node.metadata else None)
                or raw_agent_id
                or ""
            )
            # Resolve display name from team members
            if raw_agent_id:
                for tm_no, tm_name in name_map.items():
                    if (raw_agent_id == tm_no
                            or raw_agent_id in tm_no):
                        agent_name = tm_name
                        break
                # Prefix matching fallback
                if not any(
                    raw_agent_id == tm_no or raw_agent_id in tm_no
                    for tm_no in name_map
                ):
                    prefix = raw_agent_id.split("-")[0].split("_")[0]
                    for tm_no, tm_name in name_map.items():
                        if prefix and prefix == tm_no.split("_")[0]:
                            agent_name = tm_name
                            break

            # Final fallback: use metadata role or node_id
            if not agent_name:
                agent_name = (
                    (node.metadata.get("role") if node.metadata else None)
                    or (node.metadata.get("agent_role") if node.metadata else None)
                    or node.node_id
                )

            node_data = {
                "node_id": node.node_id,
                "agent_id": raw_agent_id,
                "agent_no": raw_agent_id,
                "agent_name": agent_name,
                "agent_ids": node.assigned_agent_ids,
                "assigned_agent_ids": node.assigned_agent_ids,
                "requirement": (
                    node.requirement.to_dict()
                    if hasattr(node.requirement, "to_dict")
                    else str(node.requirement)
                ),
                "status": (
                    node.status.value
                    if hasattr(node.status, "value")
                    else str(node.status)
                ),
                "metadata": node.metadata or {},
            }
            nodes_data.append(node_data)
            node_dependencies[node.node_id] = sorted(node.dependencies)

        graph_data = {
            "nodes": nodes_data,
            "node_dependencies": node_dependencies,
            "topological_order": graph.topological_order(),
            "completed_nodes": [],
        }

        # --- Build agent configs ---
        # Pre-collect work agent assignments so scaffold knows the team
        # structure: who does what, for repo layout decisions.
        _work_assignments: list[dict] = []
        for nd in nodes_data:
            meta = nd.get("metadata") or {}
            if not meta.get("is_scaffold"):
                req = nd.get("requirement", "")
                if isinstance(req, dict):
                    req_text = req.get("description", "") or str(req)
                else:
                    req_text = str(req)
                for aid in (nd.get("assigned_agent_ids") or []):
                    role = self._agent_id_to_role(aid)
                    _work_assignments.append({
                        "agent_id": aid,
                        "role": role,
                        "agent_name": nd.get("agent_name", ""),
                        "requirement": req_text[:200],
                    })

        seen_roles: dict[str, dict] = {}
        for node_data in nodes_data:
            agent_ids = node_data.get("assigned_agent_ids") or []
            meta = node_data.get("metadata") or {}
            for aid in agent_ids:
                if aid not in seen_roles:
                    if meta.get("is_scaffold"):
                        seen_roles[aid] = {
                            "agent_id": aid,
                            "role": "scaffold",
                            "system_prompt": self._get_scaffold_prompt(
                                agent_configs=_work_assignments,
                            ),
                        }
                    else:
                        role = self._agent_id_to_role(aid)
                        # Resolve display name + template from team_members
                        dn = ""
                        tmpl = ""
                        for tm in self.config.get("team_members", []):
                            tm_id = tm.get("agent_id", "")
                            if aid == tm_id or tm_id in aid or aid in tm_id:
                                dn = tm.get("name", "")
                                tmpl = tm.get("template", "")
                                break
                        if not dn:
                            for tm_no, tm_name in name_map.items():
                                if aid == tm_no or tm_no in aid or aid in tm_no:
                                    dn = tm_name
                                    break
                        seen_roles[aid] = {
                            "agent_id": aid,
                            "role": role,
                            "template": tmpl,
                            "display_name": dn or meta.get("agent_name", ""),
                            "system_prompt": self._get_agent_prompt(role),
                        }

        agent_configs = list(seen_roles.values())
        if not agent_configs:
            agent_configs = [{
                "agent_id": "agent-general",
                "role": "developer",
                "system_prompt": "You are a full-stack developer.",
            }]

        # Build role → display_name mapping for SSE events
        role_name_map: dict[str, str] = {}
        for config in agent_configs:
            agent_id = config["agent_id"]
            role = config["role"]
            display_name = name_map.get(agent_id, "")
            if display_name:
                role_name_map[role] = display_name
        self.sse.set_agent_names(role_name_map)

        return graph_data, agent_configs

    @staticmethod
    def _infer_tags(content: str, artifact_type: str = "") -> list[str]:
        """Infer capability tags from requirement content.

        Args:
            content: Requirement text.
            artifact_type: Project artifact type.

        Returns:
            List of inferred tag strings.
        """
        tags: list[str] = []
        lower = content.lower()

        tag_keywords = {
            "frontend": ["前端", "页面", "ui", "界面", "react", "vue", "css"],
            "backend": ["后端", "api", "接口", "数据库", "服务端", "server"],
            "design": ["设计", "原型", "视觉", "ux", "ui设计"],
            "mobile": ["移动", "app", "ios", "android", "小程序"],
            "devops": ["部署", "ci", "docker", "运维", "监控"],
            "testing": ["测试", "qa", "自动化测试"],
        }
        for tag, keywords in tag_keywords.items():
            if any(kw in lower for kw in keywords):
                tags.append(tag)

        if artifact_type:
            tags.append(artifact_type)

        return tags or ["general"]

    @staticmethod
    def _agent_id_to_role(agent_id: str) -> str:
        """Convert agent ID to a role name."""
        role = agent_id.lower()
        for suffix in ("_agent", "-agent", "_specialist", "-specialist"):
            role = role.replace(suffix, "")
        role = role.rstrip("_-0123456789")
        return role or "developer"

    def _get_topology_constraint(self) -> str:
        """Build deployment topology constraint text from config.

        Returns:
            str: Topology constraint paragraph, or empty string if static/unset.
        """
        topology = self.config.get("deployment_topology", "")
        if topology == "server":
            return (
                "\n\n## Deployment topology: server\n"
                "This project requires at least one server-side process. "
                "You MUST produce a runnable backend service (API server, "
                "database access, etc.). Do NOT use localStorage or "
                "in-memory data to fake persistence — the project needs "
                "real server-side storage."
            )
        elif topology == "multi_service":
            return (
                "\n\n## Deployment topology: multi_service\n"
                "This project requires multiple cooperating services "
                "(e.g. frontend + backend API + admin panel). "
                "Each service must be independently startable. "
                "Do NOT use localStorage or in-memory data to fake "
                "persistence — the project needs real server-side storage."
            )
        return ""

    def _get_manifest_instruction(self) -> str:
        """Build hivecore.run.json manifest instruction.

        Returns:
            str: Manifest instruction paragraph.
        """
        topology = self.config.get("deployment_topology", "")
        if topology in ("server", "multi_service"):
            return (
                "\n\n## Runtime manifest (REQUIRED)\n"
                "After coding, create `hivecore.run.json` in the project "
                "root to declare how to run the project:\n"
                "```json\n"
                '{\n'
                '  "services": [\n'
                '    {\n'
                '      "name": "service name",\n'
                '      "root": "./relative/path",\n'
                '      "install": "dependency install command (optional)",\n'
                '      "build": "build command (optional)",\n'
                '      "start": "start command, must bind 0.0.0.0:${PORT}",\n'
                '      "port": 8081,\n'
                '      "healthcheck": "/health",\n'
                '      "entry": true\n'
                '    }\n'
                '  ]\n'
                '}\n'
                "```\n"
                "- `entry: true` means this service has a user-facing UI "
                "(generates a 'visit' button in delivery page).\n"
                "- Each service gets its own port (8081, 8082, ..., 8085 max).\n"
                "- Use `${PORT}` placeholder in start command; system replaces it.\n"
                "- Start command must run in foreground, bind 0.0.0.0."
            )
        return ""

    def _get_scaffold_prompt(
        self, agent_configs: list[dict] | None = None,
    ) -> str:
        """Generate system prompt for the scaffold agent.

        Args:
            agent_configs (`list[dict] | None`):
                Work agent configs. When provided, scaffold receives
                team role information so it can decide whether to
                create a multi-repo layout (``.hivecore/repos.json``).
        """
        base = (
            "You are a project planner. Your job is to analyze the "
            "requirement and create the initial project structure "
            "(directory layout, config files, dependencies). "
            "Do NOT implement features — only scaffold.\n\n"
            f"Requirement:\n{self.requirement[:2000]}"
        )

        if agent_configs:
            # Group by agent to show role → requirements mapping
            agent_reqs: dict[str, list[str]] = {}
            agent_names: dict[str, str] = {}
            for cfg in agent_configs:
                role = cfg.get("role", cfg.get("agent_id", ""))
                name = cfg.get("agent_name", role)
                req = cfg.get("requirement", "")
                agent_names[role] = name
                agent_reqs.setdefault(role, []).append(req)

            if len(agent_reqs) >= 2:
                lines = ["\n\n## 团队成员与分工\n"]
                lines.append(
                    f"将有 **{len(agent_reqs)} 个 Agent** 并行开发，"
                    "每个 Agent 独立 push 到自己的仓库：\n"
                )
                for role, reqs in agent_reqs.items():
                    name = agent_names.get(role, role)
                    lines.append(f"\n### {name} (role: `{role}`)")
                    for r in reqs:
                        lines.append(f"- {r[:150]}")

                lines.append(
                    "\n\n## 仓库拆分决策（重要）\n\n"
                    "根据上述分工，判断哪些 Agent 可以共享仓库、"
                    "哪些必须拆分：\n"
                    "- **相同技术栈**的 Agent（如 UI 设计 + 前端开发）"
                    "→ 共享一个仓库\n"
                    "- **不同技术栈**的 Agent（如前端 + 后端）"
                    "→ 各自独立仓库\n"
                    "- 只有 1 个 Agent，或所有 Agent 改同一套文件 "
                    "→ 不拆分\n\n"
                    "如果需要拆分，**必须**创建 "
                    "`.hivecore/repos.json`，格式参考 CLAUDE.md。\n"
                    "`agents` 字段填写对应的 role 名。"
                )
                base += "\n".join(lines)

        return base + self._get_topology_constraint()

    def _get_agent_prompt(self, role: str) -> str:
        """Generate system prompt for a work agent."""
        base = (
            f"You are a {role} developer working on a team project. "
            "Complete your assigned tasks, write clean code, and "
            "commit your changes. Coordinate with other agents via "
            "the shared directory if needed."
        )
        return base + self._get_topology_constraint() + self._get_manifest_instruction()

    def _fallback_assignment(
        self,
        intent: Any,
        team_members: list[dict],
    ) -> Any:
        """Fallback: round-robin assign requirements to team members.

        Used when AA plan_strategy fails.

        Args:
            intent: IntentRequest with requirements.
            team_members: Team member dicts from API.

        Returns:
            A StrategyPlan-compatible object.
        """
        from hivecore_core.aa import (
            AgentCapabilities,
            AgentProfile,
            CandidateRanking,
            RequirementFitBreakdown,
            StaticScore,
        )

        default_score = StaticScore()
        default_caps = AgentCapabilities()

        agent_profiles: list[AgentProfile] = []
        for tm in team_members:
            agent_data = tm.get("agent") or {}
            agent_no = agent_data.get("agent_no", "")
            if agent_no:
                agent_profiles.append(AgentProfile(
                    agent_id=agent_no,
                    name=agent_data.get("name", ""),
                    static_score=default_score,
                    capabilities=default_caps,
                    is_cold_start=True,
                    s_base=0.5,
                ))

        if not agent_profiles:
            agent_profiles = [AgentProfile(
                agent_id="agent-general",
                name="General Developer",
                static_score=default_score,
                capabilities=default_caps,
                is_cold_start=True,
                s_base=0.5,
            )]

        # Simple round-robin
        rankings: dict[str, CandidateRanking] = {}
        req_keys = list(intent.requirements.keys())
        for i, req_id in enumerate(req_keys):
            profile = agent_profiles[i % len(agent_profiles)]
            rankings[req_id] = CandidateRanking(
                profile=profile,
                s_base=0.5,
                requirement_fit=RequirementFitBreakdown(
                    score=0.5,
                    matched={},
                    missing={},
                    partial_matches={},
                    rationales=["fallback: round-robin assignment"],
                ),
                combined_score=0.5,
                cold_start_slot_reserved=False,
            )

        # Build a plan-like object
        class _FallbackPlan:
            def __init__(self, requirement_map, rankings_, edges_):
                self.requirement_map = requirement_map
                self.rankings = rankings_
                self.team_selections = {}
                self.edges = edges_

        return _FallbackPlan(
            requirement_map=intent.requirements,
            rankings_=rankings,
            edges_=[],
        )

    # ------------------------------------------------------------------
    # Phase A-0: Reference materials (user files + design prototypes)
    # ------------------------------------------------------------------

    def _prepare_reference_materials(self) -> None:
        """Download user-uploaded files and design prototypes into shared dir.

        Creates:
        - /workspace/shared/references/   — user-uploaded documents
        - /workspace/shared/prototypes/   — design session EPGZ files
        - /workspace/shared/references/_index.md — manifest for agents
        """
        refs_dir = os.path.join(self._shared_dir, "references")
        proto_dir = os.path.join(self._shared_dir, "prototypes")
        os.makedirs(refs_dir, exist_ok=True)
        os.makedirs(proto_dir, exist_ok=True)

        index_lines: list[str] = ["# Reference Materials\n"]

        # --- User-uploaded files ---
        project_files = self.config.get("project_files", [])
        if project_files:
            index_lines.append("## User-Uploaded Files\n")

        for finfo in project_files:
            name = finfo.get("name", "unknown")

            # Write extracted text as readable reference
            extracted = finfo.get("extracted_text", "")
            summary = finfo.get("content_summary", "")
            if extracted or summary:
                safe_name = name.replace("/", "_").replace("\\", "_")
                ref_path = os.path.join(refs_dir, f"{safe_name}.md")
                with open(ref_path, "w", encoding="utf-8") as f:
                    f.write(f"# {name}\n\n")
                    if summary:
                        f.write(f"## Summary\n\n{summary}\n\n")
                    if extracted:
                        f.write(f"## Content\n\n{extracted}\n")
                index_lines.append(
                    f"- **{name}** ({finfo.get('file_type', '?')}): "
                    f"`references/{safe_name}.md`"
                )
                logger.info("Reference file: %s → %s", name, ref_path)
            else:
                # No text content — just note the file in the index
                url = finfo.get("url", "")
                index_lines.append(
                    f"- **{name}** ({finfo.get('file_type', '?')})"
                    + (f" — URL: {url}" if url else " — no text content")
                )

            # Also try to download the raw file from S3 for binary refs
            url = finfo.get("url", "")
            if url and not extracted:
                self._download_s3_url(url, refs_dir, name)

        # --- Design prototypes ---
        design_sessions = self.config.get("design_sessions", [])
        if design_sessions:
            index_lines.append("\n## Design Prototypes\n")

        for ds in design_sessions:
            sid = ds.get("session_id", "?")
            pages = ds.get("page_names", [])
            page_info = ", ".join(pages[:10]) if pages else "no pages"
            index_lines.append(
                f"- **Design {sid}** ({ds.get('page_count', 0)} pages: "
                f"{page_info})"
            )

            # Write state summary as readable reference
            state_summary = ds.get("state_summary", {})
            image_assets = ds.get("image_assets", [])
            if state_summary or pages or image_assets:
                summary_path = os.path.join(
                    proto_dir, f"design_{sid[:8]}.md"
                )
                with open(summary_path, "w", encoding="utf-8") as f:
                    f.write(f"# Design Prototype {sid}\n\n")
                    f.write(f"Pages: {page_info}\n\n")
                    if state_summary:
                        f.write("## State Summary\n\n")
                        f.write(json.dumps(
                            state_summary, indent=2, ensure_ascii=False
                        ))
                        f.write("\n")
                    if image_assets:
                        f.write("\n## AI-Generated Images\n\n")
                        f.write("These images were generated during design preview. "
                                "Use them directly in your implementation.\n\n")
                        for img in image_assets:
                            f.write(f"- **{img.get('element_id', '?')}**: "
                                    f"{img.get('placeholder', '')}\n")
                            f.write(f"  - URL: `{img.get('url', '')}`\n")
                            w = img.get("width")
                            h = img.get("height")
                            if w and h:
                                f.write(f"  - Size: {w}x{h}\n")
                            f.write("\n")

            # Download EPGZ from S3 if available
            epgz_key = ds.get("epgz_s3_key", "")
            if epgz_key:
                self._download_s3_key(
                    epgz_key, proto_dir, f"design_{sid[:8]}.epgz"
                )
                index_lines.append(
                    f"  - EPGZ file: `prototypes/design_{sid[:8]}.epgz`"
                )

        # Write index file
        index_path = os.path.join(refs_dir, "_index.md")
        with open(index_path, "w", encoding="utf-8") as f:
            f.write("\n".join(index_lines) + "\n")

        total = len(project_files) + len(design_sessions)
        if total:
            logger.info(
                "Prepared %d reference materials (%d files, %d prototypes)",
                total, len(project_files), len(design_sessions),
            )

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # Sidecar agent lifecycle
    # ------------------------------------------------------------------

    async def _start_sidecar_agents(
        self,
        work_agent_ids: set[str],
        config_map: dict[str, Any],
        llm_config: dict[str, Any],
    ) -> list[Any]:
        """Health-check pre-started sidecar agents and return ready instances.

        In sidecar mode the agents are already running as separate containers
        in the same ECI ContainerGroup.  This method does NOT spawn new
        processes; it simply waits for each agent's ``/health`` endpoint to
        return HTTP 200.

        Args:
            work_agent_ids (`set[str]`):
                Agent IDs to bring online.
            config_map (`dict[str, Any]`):
                Per-agent config keyed by agent_id.
            llm_config (`dict[str, Any]`):
                LLM configuration (unused here, kept for interface parity).

        Returns:
            `list[Any]`:
                List of healthy ``AgentInstance`` objects.
        """
        import httpx
        from .process_launcher import AgentInstance

        health_timeout = int(
            os.environ.get("AGENT_HEALTH_TIMEOUT", "120")
        )

        instances: list[AgentInstance] = []
        for aid in work_agent_ids:
            sidecar_info = self._sidecar_map.get(aid, {})
            port = int(sidecar_info.get("port", 0))
            role = sidecar_info.get(
                "role", config_map.get(aid, {}).get("role", aid)
            )
            url = f"http://127.0.0.1:{port}"
            inst = AgentInstance(
                agent_id=aid,
                role=role,
                url=url,
                port=port,
                status="pending",
            )
            instances.append(inst)

        ready: list[AgentInstance] = []
        deadline = asyncio.get_event_loop().time() + health_timeout
        async with httpx.AsyncClient(timeout=5.0) as client:
            pending = list(instances)
            while pending and asyncio.get_event_loop().time() < deadline:
                still_pending = []
                for inst in pending:
                    try:
                        resp = await client.get(f"{inst.url}/health")
                        if resp.status_code == 200:
                            inst.status = "running"
                            ready.append(inst)
                            logger.info(
                                "Sidecar agent %s (%s) healthy at %s",
                                inst.agent_id, inst.role, inst.url,
                            )
                        else:
                            still_pending.append(inst)
                    except Exception:
                        still_pending.append(inst)
                pending = still_pending
                if pending:
                    await asyncio.sleep(3)

        for inst in pending:
            inst.status = "failed"
            logger.warning(
                "Sidecar agent %s (%s) did not become healthy within %ds",
                inst.agent_id, inst.role, health_timeout,
            )

        for inst in ready:
            self._agent_instances[inst.agent_id] = inst

        return ready

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # Per-agent MCP configuration
    # ------------------------------------------------------------------

    # P-G.5 cleanup: ``_start_mcp_agent`` removed.
    # - In sidecar mode it was a no-op (cannot append a 4th container
    #   at runtime; the function logged a warning and returned ``None``).
    # - In process mode no caller relied on its work-agent registration;
    #   work agents reach team MCPs via container-level ``MCP_CONFIG``
    #   and never used ``ask_peer("mcp-agent", ...)`` in observed rounds.
    # - The mcp_manager submodule (``deploy/agent/mcp_manager/``) is kept
    #   for the dynamic /agent/mcp-config PATCH endpoint contract.

    def _build_agent_mcp_config(
        self,
        agent_cfg: dict,
        peers: dict[str, dict],
    ) -> str:
        """Build per-agent MCP config JSON for ``--mcp-config``.

        Combines:
        1. **Base MCP servers** from container-level ``MCP_CONFIG`` env var
           (e.g. mcp-metaso configured in start.sh)
        2. **Manifest MCP servers** from agent's profile (role-specific tools)
        3. **peer-comm** MCP server for A2A inter-agent communication

        Additional MCP servers can be pushed dynamically by the MCP Agent
        via the ``PATCH /agent/mcp-config`` hot-reload endpoint.

        Returns:
            JSON string for Claude CLI ``--mcp-config`` flag, or empty string.
        """
        servers: dict[str, dict] = {}

        # 1. Base MCP servers (from container MCP_CONFIG)
        global_mcp = os.environ.get("MCP_CONFIG", "")
        if global_mcp:
            try:
                global_cfg = json.loads(global_mcp)
                servers.update(global_cfg.get("mcpServers", {}))
            except (json.JSONDecodeError, TypeError):
                pass

        # 2. Manifest MCP servers (agent-specific)
        manifest_mcp = agent_cfg.get("mcp_servers", {})
        if isinstance(manifest_mcp, dict):
            for name, cfg in manifest_mcp.items():
                if isinstance(cfg, dict):
                    servers[name] = {
                        "command": cfg.get("command", ""),
                        "args": cfg.get("args", []),
                        **({"env": cfg["env"]} if cfg.get("env") else {}),
                    }

        # 3. peer-comm MCP server for A2A inter-agent communication
        agent_id = agent_cfg.get("agent_id", "")
        if peers:
            peers_json = json.dumps(peers, ensure_ascii=False)
            servers["peer-comm"] = {
                "command": "python3",
                "args": ["-m", "peer_comm.server"],
                "env": {
                    "TEAM_PEERS": peers_json,
                    "AGENT_ID": agent_id,
                },
            }

        # 4. reflection MCP server — self-awareness + shared memory
        servers["reflection"] = {
            "command": "python3",
            "args": ["-m", "reflection.server"],
            "env": {
                "AGENT_ID": agent_id,
                "SHARED_DIR": "/workspace/shared",
                "TASK_START_TIME": str(time.time()),
            },
        }

        # 5. Playwright MCP — headless browser for all agents
        # Pre-installed in the container; enables any agent to visually
        # verify pages, take screenshots, and interact with UIs.
        servers["playwright"] = {
            "command": "npx",
            "args": ["@playwright/mcp", "--headless"],
            "env": {
                "PLAYWRIGHT_BROWSERS_PATH": "/opt/playwright-browsers",
            },
        }

        if not servers:
            return ""

        return json.dumps({"mcpServers": servers}, ensure_ascii=False)

    @staticmethod
    def _build_identity_prompt(
        agent_id: str,
        role: str,
        cfg: dict,
        peers: dict[str, dict],
    ) -> str:
        """Build an identity preamble for the agent's system prompt.

        Gives the agent self-awareness: who it is, what it's responsible
        for, who its teammates are, and communication guidelines.
        """
        tags = cfg.get("tags", [])
        domains = cfg.get("domains", [])
        assigned = cfg.get("assigned_requirements", [])

        lines = [f"# 身份: {role} ({agent_id})\n"]

        # Expertise areas
        expertise = list(dict.fromkeys(
            (tags if isinstance(tags, list) else [])
            + (domains if isinstance(domains, list) else [])
        ))
        if expertise:
            lines.append(f"**专长**: {', '.join(expertise)}")

        # Responsibility scope
        if assigned:
            lines.append("\n**职责范围**:")
            for req in assigned:
                if isinstance(req, str):
                    lines.append(f"- {req}")
                elif isinstance(req, dict):
                    lines.append(
                        f"- {req.get('title', req.get('id', ''))}"
                    )

        # Team awareness
        if peers:
            lines.append("\n**团队成员**:")
            for pid, pinfo in peers.items():
                prole = pinfo.get("role", pid)
                lines.append(f"- {prole} (`{pid}`)")
            lines.append(
                "\n如果你需要其他成员的信息（如 API 格式、设计规范），"
                "可以使用 `ask_peer` 工具直接询问，无需猜测。"
            )

        # Runtime environment awareness
        lines.append(
            "\n**运行环境**: 你在一个精简容器中工作，预装了 "
            "Node.js 22、Python 3、git、sudo。**没有预装数据库**"
            "（MongoDB/MySQL/PostgreSQL/Redis）。如果项目需要数据库，"
            "你必须自行安装并启动，例如：\n"
            "- `sudo apt-get update && sudo apt-get install -y sqlite3`\n"
            "- `npm install better-sqlite3` (推荐，零配置)\n"
            "- 或安装 MongoDB: `sudo apt-get install -y gnupg && ...`\n"
            "优先选择**嵌入式方案**（SQLite、LowDB、JSON 文件），"
            "避免需要额外服务进程的数据库。如果必须用 MongoDB/MySQL，"
            "确保在代码中处理连接失败的降级逻辑。"
        )

        # Behavioral guidelines
        lines.append(
            "\n**行为准则**: 只做职责范围内的工作。"
            "遇到不确定的跨领域决策时，通过 `ask_peer` 确认或"
            "在 `/workspace/shared/messages/` 中留言。"
        )

        # API contract enforcement
        lines.append(
            "\n**API 集成规则（必须遵守）**:\n"
            "- 前端默认连接后端端口 **8000**（通过环境变量 "
            "`VITE_API_BASE_URL=http://localhost:8000` 配置）\n"
            "- 后端**必须**监听 **8000** 端口\n"
            "- 前端**必须**监听 **3000** 端口\n"
            "- 后端**必须**实现 `/health` 端点返回 200\n"
            "- API 路径约定：`/api/` 前缀，如 `/api/profile`、"
            "`/api/contact`\n"
            "- 读取 `/workspace/shared/contracts/` 下的 API 契约"
            "文件（如果存在），确保你的实现与契约一致\n"
            "- 读取其他 Agent 的 startup manifest 片段"
            "（`/workspace/shared/startup_*.json`）了解端口配置"
        )

        # Pre-installed tools guidance
        lines.append(
            "\n**预装工具（直接使用，禁止重复安装）**:\n"
            "- **Playwright + Chromium** 已全局安装在容器中。"
            "如果需要浏览器测试，设置环境变量后直接使用：\n"
            "  ```bash\n"
            "  export PLAYWRIGHT_BROWSERS_PATH=/opt/playwright-browsers\n"
            "  export NODE_PATH=/usr/local/lib/node_modules\n"
            "  npx playwright test  # 直接运行，无需安装\n"
            "  ```\n"
            "- **禁止**执行 `npx playwright install`、"
            "`npm install playwright`、`npm install @playwright/test` "
            "等安装命令——它们会重复下载 100+MB 浏览器二进制，"
            "浪费时间且可能失败\n"
            "- 其他预装工具：Node.js 22、Python 3、TypeScript、"
            "git、sudo 均可直接使用"
        )

        # Startup documentation requirement — each agent writes their
        # OWN manifest fragment; orchestrator merges them.
        lines.append(
            "\n**交付前必做**: 完成编码后，运行 build 验证编译通过，"
            f"然后写 `/workspace/shared/startup_{{你的agent_id}}.json`"
            "（用你自己的 agent ID 命名），只包含**你负责的** service：\n"
            "```json\n"
            '{"services": [{"name": "my-app", "cwd": "./", '
            '"install": "npm install", "build": "npm run build", '
            '"start": "node src/index.js", "port": 3000, '
            '"health": "/api/health"}]}\n'
            "```\n"
            "每个 service 包含：name, cwd(相对 repo 根), "
            "install, build(可选), start, port, health(健康检查路径)。\n"
            "**注意：不要启动服务，编排器会根据 manifest 自动启动。"
            "你只需确保 build 通过即可。**\n"
            "**重要：不要写 startup_manifest.json，"
            "写你自己的 startup_{agent_id}.json。编排器会自动合并。**"
        )

        # MCP dynamic install protocol
        if any(
            p.get("role") == "mcp-manager" for p in peers.values()
        ):
            lines.append(
                "\n**MCP 动态安装**: 如果你的任务需要某种外部工具"
                "（如图片生成、数据库访问、PDF 解析等）但当前没有对应"
                "的 MCP 服务器，请通过 `ask_peer` 联系 `mcp-agent`，"
                "描述你需要的能力。MCP Agent 会搜索并安装到你的环境。"
                "安装完成后，在你的输出中包含标记 `[MCP_RELOAD]`，"
                "系统会自动用新的 MCP 重新执行当前任务。"
            )

        # v116-3b: exploratory search as PHASE 1 (mandatory)
        # Inject before returning so ALL agents receive this regardless of role.
        lines.insert(
            0,
            "## PHASE 1: 信息搜集（必做 - v116-3b）\n\n"
            "对任何你不是 100% 确定的 spec（UI 风格规范 / API 协议 / "
            "最佳实践 / 第三方集成），use WebSearch 或 mcp__metaso__* "
            "工具搜至少 1 次参考。\n\n"
            "记录搜索结论到 `/workspace/shared/research/<agent_id>.md`，"
            "形如：\n"
            "```md\n"
            "## Google Play 2026 style\n"
            "[搜索源] https://...\n"
            "- 圆角 16px\n"
            "- 主色 #00C853\n"
            "```\n\n"
            "然后才进入 PHASE 2（实施）。\n\n"
            "---\n",
        )

        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Phase A-1: Build agent skills (enrich + search → SKILL.md)
    # ------------------------------------------------------------------

    def _agent_home_dir(self, agent_id: str) -> str:
        """Return the base .claude dir for an agent.

        In sidecar mode this is a volume mount the orchestrator can write
        to; in process mode it is the shared /home/node/.claude.
        """
        if self._sidecar_mode:
            return os.path.join("/workspace/_agent-homes", agent_id)
        return "/home/node/.claude"

    async def _build_agent_skills(
        self, agent_configs: list[dict],
    ) -> None:
        """Build Claude Code skills for each agent.

        For each agent, generates a ``SKILL.md`` under
        ``/home/node/.claude/skills/{agent_id}/`` containing:
        - YAML frontmatter (name, description, tags)
        - System prompt (role definition, enriched by LLM)
        - Domain knowledge from AI search results
        - Task scope from assigned requirements

        The flow is:
        1. Collect agent metadata from configs + team_members
        2. LLM enrichment — generate quality system_prompt / search_query
        3. AI search — fetch domain knowledge via configurable provider
        4. Write SKILL.md + reference articles

        Claude Code auto-discovers ``~/.claude/skills/*/SKILL.md``,
        so agents can invoke these via ``/skill`` without extra config.
        """
        # Collect agent data from agent_configs + team_members
        agents: list[dict] = []  # full profile dicts
        for cfg in agent_configs:
            if cfg.get("source_type") == "metaso":
                agents.append(cfg)

        for tm in self.config.get("team_members", []):
            if tm.get("source_type") != "metaso":
                continue
            aid = tm.get("agent_id", "")
            if aid and not any(a.get("agent_id") == aid for a in agents):
                profile = tm.get("profile", {})
                agents.append({
                    "agent_id": aid,
                    "name": tm.get("name", aid),
                    "role": tm.get("role", ""),
                    "tags": profile.get("tags", tm.get("tags", [])),
                    "domains": profile.get("domains", tm.get("domains", [])),
                    "system_prompt": profile.get("system_prompt", ""),
                    "search_query": profile.get("search_query", ""),
                    "assigned_requirements": profile.get(
                        "assigned_requirements", []
                    ),
                    "skills_search_queries": profile.get(
                        "skills_search_queries", []
                    ),
                    "skill_ids": profile.get("skill_ids", []),
                    "source_type": "metaso",
                })

        if not agents:
            return

        # Step 1: LLM enrichment — improve system_prompt + search_query
        await self._enrich_agent_context(agents)

        # Step 2: AI search via configurable provider
        from orchestration.search_providers import get_search_provider

        provider = get_search_provider()
        search_results = await provider.batch_search(agents)
        reader_results = await provider.batch_read(search_results)

        # Step 3: Write SKILL.md + references
        built = 0
        for agent_data in agents:
            aid = agent_data["agent_id"]
            sr = search_results.get(aid)
            # Adapt SearchResult to dict for _format_skill_md
            search_data = {"summary": sr.summary} if sr else {}
            articles = reader_results.get(aid, [])

            skill_dir = os.path.join(self._agent_home_dir(aid), "skills", aid)
            os.makedirs(skill_dir, exist_ok=True)

            # Write base skills layer (creator knowledge) if available
            base_skills_md = agent_data.get("base_skills_md", "")
            if base_skills_md:
                base_dir = os.path.join(skill_dir, "base")
                os.makedirs(base_dir, exist_ok=True)
                with open(os.path.join(base_dir, "SKILL.md"), "w", encoding="utf-8") as f:
                    f.write(base_skills_md)
                logger.info("Base skill written: %s/base/SKILL.md", aid)

            # Save full-text articles as references/*.md
            ref_dir = os.path.join(skill_dir, "references")
            if articles:
                os.makedirs(ref_dir, exist_ok=True)
            ref_files: list[dict] = []
            for i, article in enumerate(articles, 1):
                title = article.get("title", f"ref_{i}")
                safe_title = (
                    title[:60]
                    .replace("/", "_").replace("\\", "_")
                    .replace(":", "_").replace("?", "_")
                    .replace('"', "").replace("*", "")
                    .strip()
                )
                fname = f"{i}_{safe_title}.md"
                fpath = os.path.join(ref_dir, fname)
                content = article.get("content", "")
                url = article.get("url", "")
                with open(fpath, "w", encoding="utf-8") as f:
                    f.write(f"# {title}\n\n")
                    if url:
                        f.write(f"来源: {url}\n\n")
                    f.write(content)
                ref_files.append({
                    "title": title, "url": url, "file": fname,
                })

            project_id = self.project_id
            skill_md = None
            try:
                from orchestration.composer.feature_flags import (
                    composer_backed_template_enabled,
                )
                if composer_backed_template_enabled(project_id=project_id):
                    skill_md = _composer_skill_md_for_agent(agent_data=agent_data)
            except Exception:
                logger.warning(
                    "[Composer] flag check failed; using legacy path",
                    exc_info=True,
                )
            if not skill_md:
                # fallback：走原 LLM enrich + AI search 产物
                skill_md = self._format_skill_md(
                    agent_data, search_data, ref_files,
                )
            if not skill_md:
                continue

            path = os.path.join(skill_dir, "SKILL.md")
            with open(path, "w", encoding="utf-8") as f:
                f.write(skill_md)
            built += 1
            logger.info("Skill built: %s → %s (%d refs)", aid, path, len(ref_files))

        if built:
            logger.info("Built %d agent skill(s)", built)

        # Step 3.5: Install built-in platform skills (e.g. image_generation)
        self._install_builtin_skills(agents)

        # Step 3.6: Copy global CLAUDE.md + hooks to each agent home volume
        #           (sidecar only — agent containers have separate /home/node/)
        if self._sidecar_mode:
            import shutil

            global_claude_md = "/home/node/.claude/CLAUDE.md"
            global_hooks_dir = "/home/node/.claude/hooks"

            for cfg in agent_configs:
                aid = cfg["agent_id"]
                agent_home = self._agent_home_dir(aid)
                os.makedirs(agent_home, exist_ok=True)

                # Global CLAUDE.md
                if os.path.isfile(global_claude_md):
                    shutil.copy2(
                        global_claude_md,
                        os.path.join(agent_home, "CLAUDE.md"),
                    )

                # MCP hooks (log-mcp-result.sh etc.)
                if os.path.isdir(global_hooks_dir):
                    shutil.copytree(
                        global_hooks_dir,
                        os.path.join(agent_home, "hooks"),
                        dirs_exist_ok=True,
                    )

        # Step 4: Search and install skills.sh Skills
        await self._install_external_skills(agents)

    def _install_builtin_skills(
        self,
        agents: list[dict],
    ) -> None:
        """Copy built-in platform skills into every agent's skill directory.

        Built-in skills live under ``skills/`` in the backend repo.
        Currently includes ``image_generation`` which instructs agents
        to use the ``text_to_image`` MCP tool instead of writing SVG.

        In sidecar mode each agent's skills land inside its own home volume
        (``/workspace/_agent-homes/{agent_id}/skills/{agent_id}/``); in
        process mode the shared ``/home/node/.claude/skills/`` is used.

        Args:
            agents: List of agent dicts (need ``agent_id``).
        """
        import shutil

        builtin_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "skills",
        )
        if not os.path.isdir(builtin_dir):
            return

        # Only install skills that have a SKILL.md
        builtin_skills = [
            d for d in os.listdir(builtin_dir)
            if os.path.isfile(os.path.join(builtin_dir, d, "SKILL.md"))
        ]
        if not builtin_skills:
            return

        installed = 0
        for agent_data in agents:
            aid = agent_data.get("agent_id", "")
            if not aid:
                continue
            for skill_name in builtin_skills:
                src = os.path.join(builtin_dir, skill_name)
                dst = os.path.join(
                    self._agent_home_dir(aid), "skills", aid,
                    f"_builtin_{skill_name}",
                )
                try:
                    if os.path.exists(dst):
                        shutil.rmtree(dst)
                    shutil.copytree(src, dst)
                    installed += 1
                except Exception as exc:
                    logger.warning(
                        "Failed to install builtin skill %s for %s: %s",
                        skill_name, aid, exc,
                    )

        if installed:
            logger.info("Installed %d built-in skill(s) across agents", installed)

    async def _install_external_skills(
        self, agents: list[dict],
    ) -> None:
        """Search skills.sh and install matching Skills for each agent.

        Consumes ``skills_search_queries`` (deferred from suggest-agents)
        and pre-existing ``skill_ids`` from agent profiles.

        Runs ``npx skills add <id>`` inside the container for each discovered
        or pre-assigned Skill.
        """
        import asyncio
        import subprocess

        for agent_data in agents:
            aid = agent_data.get("agent_id", "")
            skill_ids: list[str] = list(agent_data.get("skill_ids", []))

            # Discover additional skills from search queries
            queries = agent_data.get("skills_search_queries", [])
            for query in queries[:5]:  # Cap at 5 queries per agent
                try:
                    proc = await asyncio.to_thread(
                        subprocess.run,
                        ["npx", "skills", "find", query],
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    import re
                    for line in (proc.stdout or "").splitlines():
                        clean = re.sub(r"\x1b\[[0-9;]*m", "", line).strip()
                        if re.match(
                            r"^[\w.\-]+/[\w.\-]+@[\w.\-]+$", clean,
                        ):
                            if clean not in skill_ids:
                                skill_ids.append(clean)
                            if len(skill_ids) >= 5:
                                break
                except Exception as e:
                    logger.warning(
                        "[Skills] search failed for '%s': %s", query, e,
                    )
                if len(skill_ids) >= 5:
                    break

            if not skill_ids:
                continue

            # Install discovered skills
            installed = 0
            for sid in skill_ids[:5]:  # Cap at 5 skills per agent
                try:
                    proc = await asyncio.to_thread(
                        subprocess.run,
                        ["npx", "skills", "add", sid],
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    if proc.returncode == 0:
                        installed += 1
                    else:
                        logger.warning(
                            "[Skills] install failed for %s: %s",
                            sid, (proc.stderr or "")[:200],
                        )
                except Exception as e:
                    logger.warning(
                        "[Skills] install error for %s: %s", sid, e,
                    )

            if installed:
                logger.info(
                    "[Skills] Agent %s: installed %d/%d skills",
                    aid, installed, len(skill_ids),
                )

    async def _enrich_agent_context(self, agents: list[dict]) -> None:
        """LLM enrichment: generate quality system_prompt + search_query.

        Uses a single LLM Tool Use call to batch-enrich all agents based
        on the project requirements context.  Results are written back to
        the agent dicts **in-place** (memory only, no DB writes).

        If the LLM call fails, the original (weak) data is preserved and
        the pipeline continues with degraded quality.

        Args:
            agents (`list[dict]`):
                Agent dicts to enrich.  Modified in-place.
        """
        # Gather project requirements for context
        requirements_data = getattr(self, "_requirements_data", None)
        if not requirements_data:
            requirements_data = self.config.get("requirements_data", [])
        if not requirements_data:
            logger.info("No requirements data for enrichment, skipping")
            return

        # Build the enrichment prompt
        req_text = "\n".join(
            f"- [{r.get('type', 'requirement')}] {r.get('content', '')}"
            for r in requirements_data
        )
        agent_descriptions = "\n".join(
            f"- agent_id={a['agent_id']}, name={a.get('name', '')}, "
            f"role={a.get('role', '')}, current_tags={a.get('tags', [])}"
            for a in agents
        )

        prompt = (
            "你是一个项目团队专家。以下是项目的需求列表和已分配的 Agent 角色。\n"
            "请为每个 Agent 生成：\n"
            "1. system_prompt：完整的角色系统提示，包含该角色在本项目中的具体职责、"
            "技术栈要求和协作规范。至少 3-5 句话。\n"
            "2. search_query：用于搜索该角色领域知识的精确查询词（中文），"
            "结合项目实际需求而非泛泛的\"最佳实践\"。\n"
            "3. tags：该角色的具体技能标签列表。\n\n"
            f"## 项目需求\n{req_text}\n\n"
            f"## Agent 列表\n{agent_descriptions}\n"
        )

        enrichment_tool = {
            "name": "enrich_agent_profiles",
            "description": "为已确定的团队角色补全能力标签和系统提示",
            "input_schema": {
                "type": "object",
                "properties": {
                    "agents": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "agent_id": {"type": "string"},
                                "system_prompt": {
                                    "type": "string",
                                    "description": "角色专属系统提示",
                                },
                                "search_query": {
                                    "type": "string",
                                    "description": "领域知识搜索查询词",
                                },
                                "tags": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "技能标签",
                                },
                            },
                            "required": [
                                "agent_id", "system_prompt",
                                "search_query", "tags",
                            ],
                        },
                    },
                },
                "required": ["agents"],
            },
        }

        try:
            from agentscope.scripts._llm_config import get_agent_llm_config

            cfg = get_agent_llm_config()
            provider = cfg["provider"]
            api_key = cfg["api_key"]
            base_url = cfg["base_url"]
            model = cfg["model"]

            if not api_key:
                logger.info("No LLM API key for enrichment, skipping")
                return

            if provider in ("zhipu-anthropic", "minimax", "anthropic", "siliconflow", "dashscope"):
                from anthropic import Anthropic

                extra_kwargs = {}
                if provider == "zhipu-anthropic":
                    extra_kwargs["default_headers"] = {
                        "Authorization": f"Bearer {api_key}",
                    }
                if provider == "minimax":
                    client = Anthropic(
                        auth_token=api_key, base_url=base_url, **extra_kwargs,
                    )
                else:
                    client = Anthropic(
                        api_key=api_key, base_url=base_url, **extra_kwargs,
                    )

                response = client.messages.create(
                    model=model,
                    system="你是一个专业的项目团队规划专家。",
                    messages=[{"role": "user", "content": prompt}],
                    max_tokens=4000,
                    tools=[enrichment_tool],
                    tool_choice={"type": "any"},
                )

                # Parse tool_use response
                enriched = None
                for block in response.content:
                    if getattr(block, "type", None) == "tool_use":
                        enriched = _unwrap_tool_input(block.input)
                        break

                if not enriched or "agents" not in enriched:
                    logger.warning("LLM enrichment returned no usable data")
                    return

                # Apply enrichment to agent dicts (in-place)
                enriched_map = {
                    e["agent_id"]: e for e in enriched["agents"]
                }
                applied = 0
                for agent_data in agents:
                    aid = agent_data["agent_id"]
                    if aid in enriched_map:
                        e = enriched_map[aid]
                        agent_data["system_prompt"] = e.get(
                            "system_prompt", agent_data.get("system_prompt", ""),
                        )
                        agent_data["search_query"] = e.get(
                            "search_query", agent_data.get("search_query", ""),
                        )
                        if e.get("tags"):
                            agent_data["tags"] = e["tags"]
                        applied += 1

                logger.info(
                    "LLM enrichment applied to %d/%d agents", applied, len(agents),
                )
            else:
                logger.info(
                    "LLM provider %s not supported for enrichment, skipping",
                    provider,
                )

        except Exception as exc:
            logger.warning(
                "LLM enrichment failed (degraded mode): %s", exc,
            )

    # _metaso_batch_search / _metaso_batch_read removed —
    # replaced by orchestration.search_providers abstraction

    @staticmethod
    def _format_skill_md(
        agent_data: dict, search_data: dict,
        ref_files: list[dict] | None = None,
    ) -> str:
        """Format a Metaso agent profile + search results as SKILL.md.

        Domain knowledge full text is saved separately under ``references/``
        and referenced from SKILL.md. Claude Code loads SKILL.md on skill
        activation and reads reference files on demand, keeping context lean.

        Args:
            agent_data: Agent config dict with name, tags, system_prompt, etc.
            search_data: Raw Metaso search API response (may be empty).
            ref_files: List of {title, url, file} dicts for saved references.

        Returns:
            SKILL.md content string.
        """
        aid = agent_data.get("agent_id", "unknown")
        name = agent_data.get("name", aid)
        role = agent_data.get("role", "")
        tags = agent_data.get("tags", [])
        domains = agent_data.get("domains", [])
        system_prompt = agent_data.get("system_prompt", "")
        search_query = agent_data.get("search_query", "")
        requirements = agent_data.get("assigned_requirements", [])

        if not system_prompt and not search_data:
            return ""

        # --- Frontmatter ---
        all_tags = list(dict.fromkeys(tags + domains))  # dedupe, keep order
        tags_str = ", ".join(all_tags) if all_tags else name
        desc = f"{name} — {role}" if role else name
        lines = [
            "---",
            f"name: {aid}",
            f'description: "{desc}"',
            f"tags: [{tags_str}]",
            "user-invocable: false",
            "allowed-tools: Read, Grep, Glob, Bash(python3 *), "
            "mcp__mcp-metaso__metaso_search, mcp__mcp-metaso__metaso_reader",
            "---",
            "",
        ]

        # --- Role definition (from LLM-generated system_prompt) ---
        lines.append(f"# {name}\n")
        if system_prompt:
            lines.append(system_prompt)
            lines.append("")

        # --- Task scope ---
        if requirements:
            lines.append("## 任务范围\n")
            for req in requirements:
                if isinstance(req, str):
                    lines.append(f"- {req}")
                elif isinstance(req, dict):
                    lines.append(f"- {req.get('title', req.get('id', ''))}")
            lines.append("")

        # --- Domain knowledge ---
        summary = search_data.get("summary", "")
        refs = ref_files or []

        if summary or refs:
            lines.append("## 领域知识\n")
            if search_query:
                lines.append(f"*搜索关键词: {search_query}*\n")
            if summary:
                lines.append(f"{summary}\n")

            if refs:
                lines.append("### 参考资料\n")
                lines.append(
                    "以下资料原文已保存在 "
                    "`${CLAUDE_SKILL_DIR}/references/` 目录，"
                    "需要时可直接读取：\n"
                )
                for i, ref in enumerate(refs, 1):
                    title = ref.get("title", f"参考 {i}")
                    url = ref.get("url", "")
                    fname = ref.get("file", "")
                    lines.append(f"{i}. **{title}**")
                    if url:
                        lines.append(f"   来源: {url}")
                    if fname:
                        lines.append(
                            f"   文件: "
                            f"`${{CLAUDE_SKILL_DIR}}/references/{fname}`"
                        )
                    lines.append("")

        # --- Search tool hint ---
        lines.append("## 补充搜索\n")
        lines.append(
            "如果以上知识不够，可使用 `metaso_search` 工具"
            "搜索更多领域资料。"
        )
        lines.append("")

        return "\n".join(lines)

    @staticmethod
    def _download_s3_url(url: str, target_dir: str, name: str) -> bool:
        """Download a file from S3/CloudFront URL to target directory."""
        try:
            import httpx
            safe = name.replace("/", "_").replace("\\", "_")
            path = os.path.join(target_dir, safe)
            with httpx.Client(timeout=30, follow_redirects=True) as client:
                resp = client.get(url)
                if resp.status_code == 200:
                    with open(path, "wb") as f:
                        f.write(resp.content)
                    logger.debug("Downloaded %s → %s", url[:80], path)
                    return True
        except Exception as exc:
            logger.debug("Failed to download %s: %s", url[:80], exc)
        return False

    @staticmethod
    def _download_s3_key(
        s3_key: str, target_dir: str, filename: str,
    ) -> bool:
        """Download a file from S3 by key to target directory."""
        try:
            import boto3
            bucket = os.environ.get("S3_MEDIA_BUCKET", "hivecore-media")
            s3 = boto3.client("s3")
            path = os.path.join(target_dir, filename)
            s3.download_file(bucket, s3_key, path)
            logger.debug("Downloaded s3://%s/%s → %s", bucket, s3_key, path)
            return True
        except Exception as exc:
            logger.debug(
                "Failed to download s3 key %s: %s", s3_key[:80], exc
            )
        return False

    async def run(self) -> dict[str, Any]:
        """Execute the full orchestration pipeline with multi-round retry.

        Runs up to ``max_rounds`` iterations of:
            execute → merge → accept → (retry if score < 90%)

        If the config contains ``departments``, delegates to
        :meth:`run_hierarchical` for multi-department coordination.

        Returns:
            Result dict with keys: success, summary, acceptance,
            files, s3_keys, rounds, total_rounds.
        """
        # Hierarchical management: disabled (placeholder not ready)
        # TODO: re-enable when run_hierarchical is fully implemented
        if False and self.config.get("departments"):
            logger.info(
                "run: departments detected, delegating to run_hierarchical",
            )
            return await self.run_hierarchical()

        # Phase A-1: Fetch data from API and build TaskGraph (new mode)
        # Or use pre-built graph_data from config (legacy mode)
        if "graph_data" in self.config:
            # Legacy mode: Celery already built the graph
            graph_data = self.config["graph_data"]
            agent_configs = self.config["agent_configs"]
            llm_config = self.config.get("llm_config", {})
            # Store requirements_data for topology visualization
            if self.config.get("requirements_data"):
                self._requirements_data = self.config["requirements_data"]
        else:
            # New mode: fetch from API and build graph in-container
            graph_data, agent_configs, llm_config = await self._fetch_and_plan()

        # peer-comm push bootstrap: seed shared/contracts/api_spec.json.
        # Placed after both mode branches so agent_configs is guaranteed set
        # (it holds the canonical role enum needed for backend-owner matching).
        if os.environ.get("HIVECORE_PEER_PUSH", "1") != "0":
            _reqs = getattr(self, "_requirements_data", None) or []
            await self._generate_and_persist_contract(_reqs, agent_configs)

        # Phase A-0: Download user-uploaded files and design prototypes
        self._prepare_reference_materials()

        # Phase A-1: Build agent skills (Metaso profile → SKILL.md)
        await self._build_agent_skills(agent_configs)

        # Phase A-1.5: Built-in skills are already installed inside
        # _build_agent_skills() → _install_builtin_skills().

        # Phase A-1.6 (P-G.1): Install image-baked skills baseline to
        # each agent's home volume.  Standard Claude Code path
        # ``skills/{name}/`` so the sidecar's CCC picks them up on
        # next task spawn.
        #
        # NOTE (B.7): dynamic (registry) skills from consensus.repos[].skills
        # are NOT available here — consensus runs inside _execute_task_graph
        # which is called from within the round loop (after this point).  A
        # second pass of prepare_agent_home that adds dynamic_skills fires
        # inside _execute_task_graph right after _run_consensus sets
        # self.config["_original_consensus"].  See Phase B.2-skills below.
        if self._sidecar_mode and agent_configs:
            from orchestration.agent_home_preparer import prepare_agent_home

            for _cfg in agent_configs:
                _aid = _cfg.get("agent_id")
                if not _aid:
                    continue
                try:
                    _report = prepare_agent_home(
                        agent_id=_aid,
                        home_root=self._agent_home_dir(_aid),
                        # dynamic_skills omitted: baked-only baseline pass.
                        # Dynamic layer applied in Phase B.2-skills (B.7).
                    )
                    # Phase A-1.6 runs once before the round loop; overwrite is safe.
                    self._skill_install_reports[_aid] = _report
                except Exception:
                    logger.exception(
                        "[%s] prepare_agent_home failed; continuing without "
                        "baked-skill baseline",
                        _aid,
                    )

        acceptance_feedback: list[str] | None = self.config.get(
            "acceptance_feedback"
        )
        current_graph_data = graph_data
        self.config["_original_graph_data"] = graph_data
        rounds_history: list[dict] = []
        final_result: dict[str, Any] = {
            "success": False,
            "summary": "",
            "acceptance": {},
            "files": [],
            "s3_keys": {},
            "file_details": [],
            "rounds": [],
            "total_rounds": 0,
        }

        self.sse.on_execution_started()

        try:
            # Continuous Roundtable state: track whether agents are
            # still alive from the previous round so fix rounds can
            # push tasks directly instead of restarting everything.
            _agents_alive = False

            # Monotonic checkpoint: track best score and its result.
            # If a fix round regresses, revert to best state.
            _best_score = 0.0
            _best_result: dict[str, Any] | None = None
            _best_round = 0
            _consecutive_regressions = 0
            # v112: selective revert 无进展保护
            _selective_no_progress = 0

            for round_num in range(1, self.max_rounds + 1):
                self.sse.on_progress(
                    phase="round_start",
                    message=f"Round {round_num}/{self.max_rounds}",
                )
                logger.info(
                    "=== Round %d/%d ===", round_num, self.max_rounds
                )

                if _agents_alive and self._agent_instances:
                    # Continuous roundtable: agents still running —
                    # execute a lightweight fix round.
                    round_result = await self._execute_fix_round(
                        current_graph_data,
                        agent_configs,
                        llm_config,
                        acceptance_feedback,
                        round_num,
                    )
                else:
                    # First round or full restart — complete execution.
                    round_result = await self._execute_single_round(
                        current_graph_data,
                        agent_configs,
                        llm_config,
                        acceptance_feedback,
                        round_num,
                    )
                rounds_history.append(round_result)

                # Emit round_completed for frontend real-time visibility
                self.sse.on_round_completed(
                    round_number=round_num,
                    max_rounds=self.max_rounds,
                    acceptance=round_result.get("acceptance", {}),
                    success=round_result.get("success", False),
                )

                # Roadmap §3.3 G3 adoption-hook: write SkillAdoptionRecord rows
                # for the just-completed round. Source mapping is
                # ``self._round_skill_assignments`` populated after R4 LLM's
                # ``_split_skill_sources`` (catalog + create unions per agent).
                try:
                    if self._round_skill_assignments and self.project_id:
                        from orchestration.composer.skill_adoption import (
                            write_adoption_records,
                        )
                        written = write_adoption_records(
                            project_id=int(self.project_id),
                            round_seq=round_num,
                            agent_skill_assignments=self._round_skill_assignments,
                        )
                        if written:
                            logger.info(
                                "[skill-adoption] round %d wrote %d records",
                                round_num, written,
                            )
                except Exception as adoption_exc:  # noqa: BLE001
                    logger.warning(
                        "[skill-adoption] round %d failed: %s",
                        round_num, adoption_exc,
                    )

                acceptance = round_result.get("acceptance", {})
                score = acceptance.get("score", 0)
                status = acceptance.get("status", "skipped")

                # ── Three-state measurement: invalid ≠ regression ──
                # When the UX runner crashed and retries were exhausted,
                # the round was never actually measured (score is None,
                # status "measurement_invalid").  Treating that as a
                # regression would revert good work and poison the
                # consecutive-regression counter.  Re-measure once (only
                # acceptance, not execution); if still invalid, fall
                # through to the normal flow with a neutral score so the
                # round is neither checkpointed nor reverted.
                if status == "measurement_invalid":
                    logger.warning(
                        "Round %d measurement invalid (%s) — "
                        "re-measuring (acceptance only)",
                        round_num,
                        acceptance.get("measurement_invalid_reason", ""),
                    )
                    try:
                        _accept_cfg = self.config.get(
                            "acceptance_llm_config",
                        )
                        if _accept_cfg and _accept_cfg.get(
                            "anthropic_api_key",
                        ):
                            _accept_llm = dict(llm_config)
                            _accept_llm.update(_accept_cfg)
                        else:
                            _accept_llm = llm_config
                        acceptance = await self._run_acceptance(
                            _accept_llm,
                        )
                        round_result["acceptance"] = acceptance
                        score = acceptance.get("score", 0)
                        status = acceptance.get("status", "skipped")
                    except Exception as _remeasure_exc:
                        logger.warning(
                            "Round %d re-measure failed: %s",
                            round_num, _remeasure_exc,
                        )
                    if status == "measurement_invalid":
                        # Still unmeasurable — do not update best, do not
                        # revert, do not count as a regression, do not
                        # generate fix tasks.  Continue with the next
                        # round rather than deadlocking on this one.
                        logger.warning(
                            "Round %d still measurement invalid after "
                            "re-measure — skipping checkpoint/revert, "
                            "continuing to next round",
                            round_num,
                        )
                        acceptance_feedback = [
                            "上一轮 UX 验收测量失败（验证器进程崩溃），"
                            "本轮请确保服务可访问后重新交付。",
                        ]
                        continue
                    # Re-measure produced a usable score → normalize a
                    # None score to 0.0 so downstream comparisons are safe.
                    if score is None:
                        score = 0.0

                # Check if passed
                if (
                    round_result.get("success")
                    and (
                        status in ("passed", "skipped")
                        or score >= self.ACCEPTANCE_THRESHOLD
                    )
                ):
                    logger.info(
                        "Round %d passed (score=%.0f%%)",
                        round_num, score * 100,
                    )
                    final_result.update({
                        "success": True,
                        "acceptance": acceptance,
                        "files": round_result.get("files", []),
                        "s3_keys": round_result.get("s3_keys", {}),
                        "file_details": round_result.get("file_details", []),
                        "outputs": round_result.get("outputs", []),
                    })
                    break

                # Check if execution itself failed (not just acceptance)
                if not round_result.get("execution_ok"):
                    logger.error(
                        "Round %d execution failed, stopping retries",
                        round_num,
                    )
                    # Use best round if available
                    if _best_result and _best_score > 0:
                        logger.info(
                            "Delivering best round %d (%.0f%%) "
                            "despite execution failure",
                            _best_round, _best_score * 100,
                        )
                        final_result.update({
                            "success": _best_score >= 0.5,
                            **_best_result,
                        })
                    else:
                        final_result["acceptance"] = acceptance
                        final_result["outputs"] = round_result.get(
                            "outputs", [],
                        )
                    break

                # ── Monotonic checkpoint ─────────────────────────
                if score > _best_score:
                    _best_score = score
                    _best_result = {
                        "acceptance": acceptance,
                        "files": round_result.get("files", []),
                        "s3_keys": round_result.get("s3_keys", {}),
                        "file_details": round_result.get(
                            "file_details", [],
                        ),
                        "outputs": round_result.get("outputs", []),
                    }
                    _best_round = round_num
                    _consecutive_regressions = 0
                    # v112: best 更新同时重置 selective 计数
                    _selective_no_progress = 0
                    # Git tag best state in each agent clone
                    for aid, inst in self._agent_instances.items():
                        if "mcp" in aid:
                            continue
                        clone_dir = os.path.join(
                            self.workspace.worktree_base,
                            f"agent-{aid}",
                        )
                        if os.path.isdir(os.path.join(clone_dir, ".git")):
                            try:
                                subprocess.run(
                                    ["git", "tag", "-f", "best"],
                                    cwd=clone_dir,
                                    capture_output=True, timeout=10,
                                )
                            except Exception:
                                pass
                    logger.info(
                        "Checkpoint: new best score %.0f%% at round %d",
                        score * 100, round_num,
                    )
                elif round_num > 1 and score < _best_score:
                    # v111: prefer selective revert when LLM marks specific
                    # fatal_files; fall back to global revert otherwise.
                    fatal_files = acceptance.get("fatal_files", []) or []
                    if 0 < len(fatal_files) <= 10:
                        logger.warning(
                            "Regression: %.0f%% < best %.0f%% (round %d). "
                            "Selective revert: %d fatal_files",
                            score * 100, _best_score * 100, _best_round,
                            len(fatal_files),
                        )
                        # v112: selective 无进展计数（入 selective 分支即记）
                        _selective_no_progress += 1
                        for aid, inst in self._agent_instances.items():
                            if "mcp" in aid:
                                continue
                            clone_dir = os.path.join(
                                self.workspace.worktree_base,
                                f"agent-{aid}",
                            )
                            # v111 fix: iterate sub-repos so per-file
                            # checkout runs inside the correct git
                            # repository (multi-repo mode has
                            # frontend/ + backend/ subdirs).
                            reverted_in_any_repo = False
                            try:
                                sub_repos = list(
                                    self.workspace.iter_repo_dirs(clone_dir)
                                )
                            except Exception:
                                sub_repos = []
                            if not sub_repos:
                                # single-repo fallback: clone_dir IS
                                # the repo
                                if os.path.isdir(
                                    os.path.join(clone_dir, ".git")
                                ):
                                    sub_repos = [clone_dir]
                            for repo_dir in sub_repos:
                                for fpath in fatal_files:
                                    # Strip repo prefix if present
                                    # (e.g. "frontend/src/x.css" →
                                    # "src/x.css" when repo_dir is
                                    # /workspace/agent-X/frontend)
                                    rel = fpath
                                    repo_basename = os.path.basename(
                                        repo_dir,
                                    )
                                    prefix = f"{repo_basename}/"
                                    if fpath.startswith(prefix):
                                        rel = fpath[len(prefix):]
                                    try:
                                        r = subprocess.run(
                                            ["git", "checkout", "best",
                                             "--", rel],
                                            cwd=repo_dir,
                                            capture_output=True,
                                            timeout=10,
                                        )
                                        if r.returncode == 0:
                                            reverted_in_any_repo = True
                                    except Exception:
                                        pass
                                # Commit + push only when this sub-repo
                                # actually had staged changes (avoid
                                # empty commits in untouched sub-repos)
                                try:
                                    subprocess.run(
                                        ["git", "add", "-A"],
                                        cwd=repo_dir,
                                        capture_output=True, timeout=10,
                                    )
                                    check2 = subprocess.run(
                                        ["git", "diff", "--cached",
                                         "--quiet"],
                                        cwd=repo_dir,
                                        capture_output=True, timeout=5,
                                    )
                                    if check2.returncode != 0:
                                        # has staged changes
                                        subprocess.run(
                                            ["git", "commit", "-m",
                                             f"v111 selective revert "
                                             f"{len(fatal_files)} "
                                             f"fatal_files"],
                                            cwd=repo_dir,
                                            capture_output=True,
                                            timeout=10,
                                        )
                                        if self._use_delivery_repo:
                                            subprocess.run(
                                                ["git", "push",
                                                 "--force", "origin",
                                                 "HEAD:main"],
                                                cwd=repo_dir,
                                                capture_output=True,
                                                timeout=15,
                                            )
                                except Exception:
                                    pass
                                _reinstall_if_package_json_changed([repo_dir])  # v112
                            if reverted_in_any_repo:
                                logger.info(
                                    "[v111] %s reverted %d fatal_files, "
                                    "preserving other R%d changes",
                                    aid, len(fatal_files), round_num,
                                )
                        # v112: selective 无进展 (计数在分支入口 +=1)
                        if _selective_no_progress >= 3:
                            logger.warning("[v112] 3 consecutive selective reverts without best — escalating to global revert")
                            for aid in self._agent_instances:
                                if "mcp" in aid:
                                    continue
                                cd = os.path.join(self.workspace.worktree_base, f"agent-{aid}")
                                if os.path.isdir(os.path.join(cd, ".git")):
                                    try:
                                        subprocess.run(["git", "checkout", "best", "--", "."], cwd=cd, capture_output=True, timeout=10)
                                        subprocess.run(["git", "checkout", "best"], cwd=cd, capture_output=True, timeout=10)
                                    except Exception:
                                        pass
                                _reinstall_if_package_json_changed(list(self.workspace.iter_repo_dirs(cd)))  # v112
                            # v112 fix: 与 fallback 一致 — 升级到 global revert 后
                            # 必须 force-push 到 delivery bare repos，否则下一轮
                            # clone_for_acceptance 仍会拉到 selective revert 残留状态。
                            if self._use_delivery_repo:
                                for aid2 in self._agent_instances:
                                    if "mcp" in aid2:
                                        continue
                                    clone2 = os.path.join(
                                        self.workspace.worktree_base,
                                        f"agent-{aid2}",
                                    )
                                    for repo_dir in (
                                        self.workspace.iter_repo_dirs(clone2)
                                    ):
                                        try:
                                            subprocess.run(
                                                ["git", "push", "--force",
                                                 "origin", "HEAD:main"],
                                                cwd=repo_dir,
                                                capture_output=True, timeout=15,
                                            )
                                        except Exception:
                                            pass
                                logger.info(
                                    "[v112] Delivery bare repos reverted to "
                                    "best after selective escalation"
                                )
                            _consecutive_regressions += 1
                            _selective_no_progress = 0
                            # v112: 同 v111 fallback — 升级后 _consec_reg
                            # 累积到 3 触发 early-stop
                            if _consecutive_regressions >= 3:
                                logger.warning(
                                    "[v112] 3 consecutive regressions after "
                                    "selective escalation — stopping early. "
                                    "Delivering best round %d (%.0f%%)",
                                    _best_round, _best_score * 100,
                                )
                                if _best_result:
                                    deliver = _best_result
                                    deliver_score = _best_score
                                    is_deliverable = deliver_score >= 0.5
                                    final_result.update({
                                        "success": is_deliverable,
                                        **deliver,
                                    })
                                break
                    else:
                        # Fallback: empty fatal_files OR > 10 → original
                        # global revert behavior unchanged.
                        logger.warning(
                            "Regression: %.0f%% < best %.0f%% (round %d). "
                            "Reverting to best checkpoint (fatal_files=%d, "
                            "fallback to global revert).",
                            score * 100, _best_score * 100, _best_round,
                            len(fatal_files),
                        )
                        for aid, inst in self._agent_instances.items():
                            if "mcp" in aid:
                                continue
                            clone_dir = os.path.join(
                                self.workspace.worktree_base,
                                f"agent-{aid}",
                            )
                            if os.path.isdir(os.path.join(clone_dir, ".git")):
                                try:
                                    subprocess.run(
                                        ["git", "checkout", "best", "--", "."],
                                        cwd=clone_dir,
                                        capture_output=True, timeout=10,
                                    )
                                    subprocess.run(
                                        ["git", "checkout", "best"],
                                        cwd=clone_dir,
                                        capture_output=True, timeout=10,
                                    )
                                except Exception:
                                    pass
                            _reinstall_if_package_json_changed(list(self.workspace.iter_repo_dirs(clone_dir)))  # v112
                        # Force-push reverted state to delivery bare repos
                        # so clone_for_acceptance gets clean "best" code.
                        if self._use_delivery_repo:
                            for aid2, _ in self._agent_instances.items():
                                if "mcp" in aid2:
                                    continue
                                clone2 = os.path.join(
                                    self.workspace.worktree_base,
                                    f"agent-{aid2}",
                                )
                                for repo_dir in (
                                    self.workspace.iter_repo_dirs(clone2)
                                ):
                                    try:
                                        subprocess.run(
                                            ["git", "push", "--force",
                                             "origin", "HEAD:main"],
                                            cwd=repo_dir,
                                            capture_output=True, timeout=15,
                                        )
                                    except Exception:
                                        pass
                            logger.info(
                                "Delivery bare repos reverted to best"
                            )
                        # Early exit on consecutive regressions (fallback
                        # path only — selective revert doesn't increment)
                        _consecutive_regressions += 1
                        if _consecutive_regressions >= 3:
                            logger.warning(
                                "3 consecutive regressions — stopping "
                                "early. Delivering best round %d (%.0f%%)",
                                _best_round, _best_score * 100,
                            )
                            if _best_result:
                                deliver = _best_result
                                deliver_score = _best_score
                                is_deliverable = deliver_score >= 0.5
                                final_result.update({
                                    "success": is_deliverable,
                                    **deliver,
                                })
                            break

                # ── Per-requirement regression detection ─────────
                # Even when overall score improves, individual
                # requirements may regress (fix 2, break 1).
                # Flag these so the next round explicitly addresses
                # the regressions.
                _regressed_reqs: list[str] = []
                if round_num > 1:
                    prev_per_req = self.config.get(
                        "_prev_acceptance_per_req", {},
                    )
                    cur_per_req = acceptance.get(
                        "per_requirement", {},
                    )
                    for rid, prev in prev_per_req.items():
                        if not isinstance(prev, dict):
                            continue
                        cur = cur_per_req.get(rid, {})
                        if not isinstance(cur, dict):
                            continue
                        if prev.get("passed") and not cur.get("passed"):
                            _regressed_reqs.append(rid)
                    if _regressed_reqs:
                        logger.warning(
                            "Per-requirement regression in round %d: "
                            "%s (were passing, now failing)",
                            round_num, _regressed_reqs,
                        )
                        self.sse.on_progress(
                            phase="regression_detected",
                            message=(
                                f"⚠️ 回归检测: {len(_regressed_reqs)} 个"
                                "之前通过的需求现在失败了: "
                                + ", ".join(_regressed_reqs)
                            ),
                        )
                        # 方案 B: auto-revert files implementing regressed
                        # reqs.  Extract URL/file hints from prev reason
                        # text and git checkout best -- <file> those files
                        # in every agent clone.  This prevents losing
                        # R_{n-1}'s working code when agent rewrites.
                        self._revert_regressed_req_files(
                            _regressed_reqs, prev_per_req,
                            action_items=acceptance.get(
                                "action_items", {},
                            ),
                        )

                # Not passed — prepare feedback for next round
                if round_num < self.max_rounds:
                    # v128 主线 2: stash structured action_items so
                    # _build_context can render per-agent targeted
                    # feedback (file:line + root cause) instead of
                    # the flat recommendations text.
                    self.config["_action_items_for_fix"] = (
                        acceptance.get("action_items", {}) or {}
                    )
                    acceptance_feedback = acceptance.get(
                        "recommendations", []
                    )
                    checks = acceptance.get("checks", [])
                    failed_checks = [
                        f"{c.get('name', '')}: {c.get('reason', '')}"
                        for c in checks
                        if isinstance(c, dict) and not c.get("passed", True)
                    ]
                    acceptance_feedback = (acceptance_feedback or []) + failed_checks

                    # Per-requirement feedback for targeted retry
                    per_req = acceptance.get("per_requirement", {})
                    for rid, rdata in per_req.items():
                        if isinstance(rdata, dict) and not rdata.get("passed", True):
                            reason = rdata.get("reason", "failed")
                            req_score = rdata.get("score", 0)
                            acceptance_feedback.append(
                                f"Requirement [{rid}] "
                                f"(score={req_score}): {reason}"
                            )

                    if not acceptance_feedback:
                        acceptance_feedback = [
                            f"Round {round_num} scored {score:.0%}, "
                            "below 90% threshold."
                        ]

                    # Anti-regression: tell next round what already passed
                    passed_reqs = [
                        rid for rid, rdata in per_req.items()
                        if isinstance(rdata, dict) and rdata.get("passed")
                    ]
                    if passed_reqs:
                        # Extract endpoint/file hints from passed reqs'
                        # descriptions for PASSED_HINTS env injection.
                        import re as _re_hints
                        _hints: set[str] = set()
                        for _rid in passed_reqs:
                            _prev = per_req.get(_rid, {})
                            if not isinstance(_prev, dict):
                                continue
                            _t = (
                                str(_prev.get("reason", ""))
                                + " " + str(_prev.get("description", ""))
                            )
                            for _m in _re_hints.finditer(
                                r"/[\w\-]+(?:/[\w\-]+)+", _t,
                            ):
                                _hints.add(_m.group(0))
                        self.config["_passed_hints"] = sorted(_hints)[:30]
                        # Write hints to shared file so
                        # anti-regression skill scripts can read them.
                        try:
                            _hint_path = os.path.join(
                                self._shared_dir, "passed_hints.txt",
                            )
                            with open(_hint_path, "w", encoding="utf-8") as _f:
                                _f.write("\n".join(sorted(_hints)[:30]))
                        except Exception as _e:
                            logger.warning(
                                "Failed to write passed_hints.txt: %s",
                                _e,
                            )

                        acceptance_feedback.insert(
                            0,
                            "⚠️ PASSED requirements (DO NOT BREAK): "
                            f"{', '.join(passed_reqs)}. "
                            "Only fix the FAILED ones.\n\n"
                            "**防回归工作流（强制，使用 anti-regression "
                            "skill）**：\n"
                            "1. 修改前必须运行：\n"
                            "   `bash /opt/skills/anti-regression/"
                            "scripts/check-diff.sh`\n"
                            "2. 若报 [WARN] protected files changed，"
                            "立即运行：\n"
                            "   `bash /opt/skills/anti-regression/"
                            "scripts/auto-revert.sh`\n"
                            "3. 查看保护文件清单：\n"
                            "   `bash /opt/skills/anti-regression/"
                            "scripts/list-protected.sh`\n"
                            "4. 仅对 FAILED req 相关文件做最小 patch"
                            "（Edit tool 而非 Write）\n"
                            "5. 完成后再次运行 check-diff.sh --final，"
                            "退出码非 0 必须重新 revert\n"
                            "6. 禁止 `rm`、整文件重写、重命名已有路由"
                        )

                    # Highlight regressions from this round so agents
                    # prioritise restoring previously-passing features.
                    if _regressed_reqs:
                        acceptance_feedback.insert(
                            0,
                            f"🚨 REGRESSION: {', '.join(_regressed_reqs)} "
                            "were PASSING in the previous round but "
                            "are now FAILING.  Orchestrator has already "
                            "auto-reverted matching files from `best` "
                            "tag — **do not overwrite them again**. "
                            "Your job: verify the reverted code works, "
                            "only add what FAILED reqs need."
                        )

                    # Persist per-requirement acceptance for next round
                    self.config["_prev_acceptance_per_req"] = (
                        acceptance.get("per_requirement", {})
                    )
                    # Full acceptance map — fix-round prompt uses this
                    # to surface PASS requirements + regressions.
                    self.config["_prev_acceptance_map"] = dict(acceptance)
                    # Save original requirement descriptions for
                    # re-validation in fix rounds
                    if "_original_req_descriptions" not in self.config:
                        self.config["_original_req_descriptions"] = {
                            n.get("node_id", ""): n.get("requirement", "")
                            for n in graph_data.get("nodes", [])
                            if n.get("node_id", "").startswith("req-")
                        }

                    # v115-3d: 老 fallback block REMOVED per 用户原则
                    # "fallback 是补救不是解决方案". Single synthesize path
                    # lives in _acceptance.py v114-1C (extended by v115-3b
                    # to cover sub-id mismatch). If per_requirement is still
                    # empty here, let it surface downstream instead of
                    # silently masking the LLM failure mode.
                    # Build fix graph: only failed requirements.
                    per_req = acceptance.get("per_requirement", {})

                    fix_graph_data, passed_node_ids = (
                        self._build_fix_graph_data(graph_data, acceptance)
                    )
                    current_graph_data = fix_graph_data
                    self.config["_passed_node_ids"] = passed_node_ids

                    self.sse.on_progress(
                        phase="retrying",
                        message=(
                            f"Round {round_num} acceptance {score:.0%} "
                            f"< 90%, retrying ({round_num + 1}/"
                            f"{self.max_rounds})..."
                        ),
                    )
                    logger.info(
                        "Round %d scored %.0f%%, retrying with %d feedback items",
                        round_num, score * 100, len(acceptance_feedback),
                    )

                    # Continuous Roundtable cleanup strategy:
                    # Always keep agents alive and preserve code.
                    # Even low scores benefit from incremental fix —
                    # full restart loses all progress and rarely helps.
                    _agents_alive = True
                    await self._cleanup_round(
                        preserve_code=True, keep_agents=True,
                    )
                else:
                    logger.info(
                        "Round %d scored %.0f%%, max rounds reached",
                        round_num, score * 100,
                    )
                    # Max rounds exhausted — deliver the BEST round's
                    # result, not the last round's.  This prevents
                    # regression from erasing earlier progress.
                    if _best_result and _best_score > score:
                        logger.info(
                            "Delivering best round %d (%.0f%%) instead "
                            "of last round %d (%.0f%%)",
                            _best_round, _best_score * 100,
                            round_num, score * 100,
                        )
                        deliver = _best_result
                        deliver_score = _best_score
                    else:
                        deliver = {
                            "acceptance": acceptance,
                            "files": round_result.get("files", []),
                            "s3_keys": round_result.get("s3_keys", {}),
                            "file_details": round_result.get(
                                "file_details", [],
                            ),
                            "outputs": round_result.get("outputs", []),
                        }
                        deliver_score = score
                    is_deliverable = deliver_score >= 0.5
                    final_result.update({
                        "success": is_deliverable,
                        **deliver,
                    })

            # Build summary and usage
            final_result["rounds"] = rounds_history
            final_result["total_rounds"] = len(rounds_history)
            final_result["usage"] = dict(self._cumulative_usage)
            acc = final_result.get("acceptance", {})
            final_result["summary"] = (
                f"{len(rounds_history)} round(s), "
                f"final acceptance: {acc.get('score', 0):.0%} "
                f"({acc.get('status', 'unknown')})"
            )

            # Collect enriched SKILL.md for writeback on success
            if final_result.get("success"):
                agent_skills = {}
                skills_base = "/home/node/.claude/skills"
                for cfg in agent_configs:
                    aid = cfg.get("agent_id", "")
                    skill_path = os.path.join(skills_base, aid, "SKILL.md")
                    if aid and os.path.exists(skill_path):
                        try:
                            with open(skill_path, "r", encoding="utf-8") as f:
                                agent_skills[aid] = f.read()
                        except Exception as exc:
                            logger.debug("Failed to read SKILL.md for %s: %s", aid, exc)
                if agent_skills:
                    final_result["agent_skills"] = agent_skills
                    logger.info("Collected %d SKILL.md for writeback", len(agent_skills))

            self.sse.on_progress(
                phase="completed",
                message=final_result["summary"],
                progress_percent=100,
            )
            # Terminal event: tells SSE view to close connection
            self.sse.on_execution_completed()

        except Exception as exc:
            logger.exception("Container orchestration failed")
            final_result["summary"] = (
                f"{type(exc).__name__}: {str(exc)[:500]}"
            )
            self.sse.on_progress(
                phase="failed", message=final_result["summary"]
            )
            self.sse.on_execution_failed(str(exc))

        finally:
            # B.7b followthrough: surface skill_install_report on the
            # final_result so it lands in OSS final_result.json and is
            # readable by the orchestrator-callback handler. Per-round
            # injections (the 7 sites added by B.7b) only populated
            # round_result; final_result.update(...) blocks never
            # carried the field forward.
            final_result["skill_install_report"] = (
                self._build_skill_install_report()
            )

            # If execution succeeded and a preview service is running,
            # keep agent processes alive so the service survives for
            # preview keepalive.  Otherwise do full cleanup.
            preview_needed = (
                final_result.get("success")
                and _check_preview_needed()
            )
            await self._cleanup(keep_services=preview_needed)

        return final_result

    # ------------------------------------------------------------------
    # Hierarchical orchestration (multi-department)

    def _prepare_dept_workspaces(self) -> list[str]:
        """Create workspace directories and write dept-config.json for each department.

        Returns:
            `list[str]`:
                List of absolute department directory paths, one per department.
        """
        from orchestration.workspace_manager import create_dept_workspace

        dept_config = self.config.get("departments", {})
        departments = dept_config.get("departments", [])
        dept_dirs = []

        for dept in departments:
            result = create_dept_workspace(
                base_dir=getattr(self, '_workspace_dir', '/workspace'),
                dept_name=dept["name"],
                agent_ids=dept.get("agent_ids", []),
                qa_agent_id=dept.get("qa_agent_id", ""),
                dept_config={
                    "name": dept["name"],
                    "description": dept.get("description", ""),
                    "requirements": dept.get("requirement_ids", []),
                    "agents": dept.get("agent_ids", []),
                    "qa_agent": dept.get("qa_agent_id", ""),
                    "dept_manager": dept.get("dept_manager_id", ""),
                    "cross_domain_deps": [
                        d for d in dept_config.get("cross_domain_deps", [])
                        if d.get("from_dept") == dept["name"]
                        or d.get("to_dept") == dept["name"]
                    ],
                },
            )
            dept_dirs.append(result["dept_dir"])

        return dept_dirs

    async def run_hierarchical(self) -> dict:
        """Run hierarchical management flow.

        Phases:
            1. Prepare workspaces and configs for each department
            2. Start dept manager + agent + QA containers (placeholder)
            3. Monitor department progress via file-based event bus
            4. Run total QA when all departments complete (placeholder)
            5. Handle total fix rounds if needed

        Returns:
            `dict`:
                Result dict from total QA with at least ``score`` and
                ``status`` keys.
        """
        import time
        from orchestration.event_bus import EventBus

        dept_config = self.config.get("departments", {})
        departments = dept_config.get("departments", [])
        dept_names = {d["name"] for d in departments}

        logger.info(
            "run_hierarchical: %d departments: %s",
            len(departments), dept_names,
        )

        # Phase 1: Prepare workspaces
        dept_dirs = self._prepare_dept_workspaces()

        # Init event bus with file persistence
        workspace = getattr(self, '_workspace_dir', '/workspace')
        self._event_bus = EventBus(
            events_dir=os.path.join(workspace, "shared", "events"),
            claims_dir=os.path.join(workspace, "shared", "claims"),
        )

        # Phase 2: Start containers (placeholder)
        await self._start_hierarchical_containers(departments)

        # Phase 3: Monitor department progress
        max_wait = 3600 * 2  # 2 hours
        poll_interval = 15
        start = time.time()

        while time.time() - start < max_wait:
            new_events = self._event_bus.scan_events()
            if new_events:
                logger.info("run_hierarchical: %d new events", new_events)

            if self._event_bus.all_departments_complete(dept_names):
                logger.info("run_hierarchical: all departments complete")
                break

            await asyncio.sleep(poll_interval)
        else:
            logger.warning("run_hierarchical: timeout after %ds", max_wait)

        # Phase 4: Total QA
        total_result = await self._run_total_qa()

        # Phase 5: Fix rounds
        max_fix = self.config.get("max_total_rounds", 2)
        for fix_num in range(max_fix):
            if total_result.get("score", 0) >= 0.9:
                break
            logger.info("run_hierarchical: total fix round %d", fix_num + 1)
            await self._run_total_fix_round(total_result)
            self._event_bus.reset_completion()

            fix_start = time.time()
            while time.time() - fix_start < max_wait:
                self._event_bus.scan_events()
                if self._event_bus.all_departments_complete(dept_names):
                    break
                await asyncio.sleep(poll_interval)

            total_result = await self._run_total_qa()

        logger.info(
            "run_hierarchical: done, score=%.2f",
            total_result.get("score", 0),
        )
        return total_result

    async def _start_hierarchical_containers(
        self, departments: list[dict]
    ) -> None:
        """Start dept manager, agent, and QA containers. Placeholder.

        Args:
            departments (`list[dict]`):
                List of department config dicts.
        """
        logger.info(
            "_start_hierarchical_containers: %d depts (placeholder)",
            len(departments),
        )

    async def _run_total_qa(self) -> dict:
        """Run total QA across all departments. Placeholder.

        Returns:
            `dict`:
                Result dict with ``score`` and ``status`` keys.
        """
        logger.info("_run_total_qa: placeholder — returning passed")
        return {"score": 1.0, "status": "passed"}

    async def _run_total_fix_round(self, qa_result: dict) -> None:
        """Publish fix requests to departments. Placeholder.

        Args:
            qa_result (`dict`):
                QA result dict from the previous total QA run.
        """
        logger.info("_run_total_fix_round: placeholder")

    async def _execute_single_round(
        self,
        graph_data: dict,
        agent_configs: list[dict],
        llm_config: dict,
        acceptance_feedback: list[str] | None,
        round_num: int,
    ) -> dict[str, Any]:
        """Execute one complete round: init → execute → merge → accept → upload.

        Returns:
            Round result dict with keys: execution_ok, success,
            outputs, acceptance, files, s3_keys.
        """
        # Track current round for acceptance report naming
        self.config["_current_round"] = round_num

        round_result: dict[str, Any] = {
            "round": round_num,
            "execution_ok": False,
            "success": False,
            "outputs": [],
            "acceptance": {},
            "files": [],
            "s3_keys": {},
        }

        # Inject feedback into config for context builder
        self.config["acceptance_feedback"] = acceptance_feedback

        # Phase A: Init workspace (repo creation deferred to after consensus)
        self._current_round = round_num
        self.sse.on_progress(
            phase="init",
            message=f"[Round {round_num}] Initialising workspace...",
        )
        if not self._use_delivery_repo:
            self.workspace.init_repo()

        # Phase B + C: Execute TaskGraph
        outputs = await self._execute_task_graph(
            graph_data, agent_configs, llm_config
        )
        round_result["outputs"] = outputs

        succeeded = [o for o in outputs if o["success"]]
        failed = [o for o in outputs if not o["success"]]

        if not succeeded:
            round_result["acceptance"] = {
                "status": "failed",
                "score": 0,
                "recommendations": [
                    f"[{o['agent_role']}] {o['error'][:200]}"
                    for o in failed
                ],
            }
            round_result["skill_install_report"] = self._build_skill_install_report()
            return round_result

        round_result["execution_ok"] = True
        service_url: str | None = None

        # ── Phase D: Clone delivery repo + post-merge ─────────
        if self._use_delivery_repo:
            self.sse.on_topology_update("accept-main", "running")
            self.sse.on_progress(
                phase="merging",
                message=f"[Round {round_num}] Preparing delivery...",
            )
            # Ensure all agent commits are in bare repos before cloning
            self.workspace.ensure_all_pushed()

            delivery_dir = self.workspace.clone_for_acceptance(
                "/workspace/delivery"
            )
            self.workspace.repo_dir = delivery_dir

            # Phase D.5: Collect Agent service URLs from manifests.
            # Agents already started services during /verify skill —
            # framework just checks they're still alive, no
            # install/build/start needed.
            if not self.skip_acceptance:
                service_url = await self._collect_agent_service_urls()
        else:
            # Legacy worktree mode: merge agent branches
            self.sse.on_topology_update("accept-main", "running")
            self.sse.on_progress(
                phase="merging",
                message=f"[Round {round_num}] Merging agent branches...",
            )
            merge = await self._smart_merge(llm_config, round_num)

            if not merge.success:
                self.sse.on_topology_update("accept-main", "failed")
                round_result["acceptance"] = {
                    "status": "failed",
                    "score": 0,
                    "recommendations": [
                        f"Merge conflict in: "
                        f"{', '.join(merge.conflict_files[:10])}"
                    ],
                }
                round_result["skill_install_report"] = self._build_skill_install_report()
                return round_result

        # Phase E: Acceptance
        if self.skip_acceptance:
            acceptance = {"status": "skipped", "score": 1.0, "recommendations": []}
        else:
            self.sse.on_progress(
                phase="acceptance",
                message=f"[Round {round_num}] Running acceptance...",
            )
            # ── Pre-acceptance integration check ─────────────
            # Non-fatal: pre-check crash must not block acceptance.
            try:
                _consensus = self.config.get("_original_consensus") or {}
                _pre_issues = await self._pre_acceptance_check(
                    _consensus, service_url,
                )
                if _pre_issues and self._agent_instances:
                    logger.warning(
                        "[PreCheck] %d issue(s), attempting micro-fix",
                        len(_pre_issues),
                    )
                    _micro_fix_ok = await self._send_precheck_fixes(
                        _pre_issues,
                        llm_config,
                        consensus=_consensus,
                        service_url=service_url,
                    )
                    if not _micro_fix_ok:
                        # v110: no longer env_failed early exit — we
                        # stash residual issues (done inside
                        # _pre_acceptance_check) and let LLM
                        # Acceptance evaluate.  best-round +
                        # ACCEPTANCE_THRESHOLD + score>=0.5
                        # double-gate prevents shipping broken code.
                        logger.warning(
                            "[PreCheck] micro-fix could not resolve "
                            "%d issue(s); proceeding to LLM "
                            "Acceptance with issues stashed as hints.",
                            len(_pre_issues),
                        )
                    service_url, _ = await self._start_services()
            except Exception as _pre_exc:
                logger.warning(
                    "[PreCheck] Failed (non-fatal): %s", _pre_exc,
                )

            acceptance_config = self.config.get("acceptance_llm_config")
            if acceptance_config and acceptance_config.get("anthropic_api_key"):
                acceptance_llm = dict(llm_config)
                acceptance_llm.update(acceptance_config)
            else:
                acceptance_llm = llm_config
            acceptance = await self._run_acceptance(
                acceptance_llm, service_url=service_url,
            )
            # Accumulate acceptance token usage with the acceptance model
            accept_model = acceptance_llm.get("model", "")
            self._accumulate_usage(
                acceptance.get("usage", {}), model=accept_model,
            )
            # v115-2b: propagate task failures from retry exhaustion to next
            # consensus R1 for explicit LLM re-planning
            if self._task_failures:
                acceptance["prior_failures"] = list(self._task_failures)
                logger.info(
                    "[v115-2b] propagating %d prior_failures to acceptance",
                    len(self._task_failures),
                )
                self._last_accept_prior_failures = list(self._task_failures)
                self._task_failures = []

        self.sse.on_topology_update("accept-main", "completed")
        self._merge_port_mismatch_into_acceptance(acceptance)
        round_result["acceptance"] = acceptance
        score = acceptance.get("score", 0)

        # Phase F: Upload (always upload, even if acceptance < threshold)
        self.sse.on_topology_update("deliver-main", "running")
        self.sse.on_progress(
            phase="uploading",
            message=f"[Round {round_num}] Uploading artifacts...",
        )

        # Try to build frontend project for static delivery
        upload_dir = self.workspace.repo_dir
        build_dir = self._build_frontend_if_needed(upload_dir)

        if self._use_delivery_repo:
            files = self.workspace.list_files(upload_dir)
        else:
            files = self.workspace.list_merged_files()

        # Upload source files
        s3_keys, file_details = await self._upload_to_s3(files)

        # If build succeeded, also upload build output under "frontend/"
        # so the CDN index.html references work correctly
        if build_dir:
            built_files = self.workspace.list_files(build_dir)
            built_keys, built_details = await self._upload_to_s3(
                built_files,
                base_dir=build_dir,
                path_prefix="frontend/",
            )
            s3_keys.update(built_keys)
            file_details.extend(built_details)
            files.extend([
                {"path": f"frontend/{bf['path']}", "size": bf.get("size", 0)}
                for bf in built_files
            ])

        round_result["files"] = files
        round_result["s3_keys"] = s3_keys
        round_result["file_details"] = file_details
        self.sse.on_topology_update("deliver-main", "completed")

        # Determine success
        round_result["success"] = (
            acceptance.get("status") in ("passed", "skipped")
            or score >= self.ACCEPTANCE_THRESHOLD
        )

        # B.7b (D8): surface per-agent skill install diagnostics
        round_result["skill_install_report"] = self._build_skill_install_report()

        return round_result

    # ------------------------------------------------------------------
    # v126 T7+T9: plan-critique helper (shared by _execute_task_graph and
    # _execute_fix_round so both fix-round dispatch paths go through the
    # adversarial gate — not only the full-restart path).
    # ------------------------------------------------------------------

    async def _apply_plan_critique_to_task(
        self,
        agent_id: str,
        task_dict: dict,
    ) -> None:
        """Apply v126 plan-critique adversarial gate to a subtask in-place.

        Checks ``_should_run_plan_critique`` + degradation tracker.  On
        pass, runs the planner/critic loop and prepends the verdict
        banner to ``task_dict['description']``; stores verdict +
        iterations in ``task_dict['metadata']``.  On degraded, tags
        metadata with ``plan_critique_verdict='degraded_skipped'`` so
        post-mortem can identify unreviewed tasks.  On R1 / opt-out /
        kill-switch, no-op.
        """
        tracker = getattr(self, "_plan_critique_tracker", None)
        should_attempt = (
            _should_run_plan_critique(self.config, task_dict)
            and (tracker is None or not tracker.is_degraded())
        )
        if should_attempt:
            passed_snap = self.config.get("_passed_reqs_snapshot", []) or []
            playbook = self.config.get("_regression_playbook", []) or []
            agent_repo = _agent_workspace_path(self, agent_id)
            adversarial = await _run_plan_critique_for_subtask(
                orchestrator_self=self,
                agent_id=agent_id,
                subtask=task_dict,
                passed_reqs_snapshot=passed_snap,
                regression_playbook=playbook,
                agent_repo_path=agent_repo,
            )
            if tracker is not None:
                tracker.record(success=(adversarial is not None))
                if tracker.is_degraded():
                    logger.warning(
                        "[v126 T9] plan-critique DEGRADED "
                        "(success=%d fail=%d); subsequent subtasks skip",
                        tracker.stats()["success"],
                        tracker.stats()["failure"],
                    )
            if adversarial is not None:
                task_dict["description"] = _inject_plan_critique_result(
                    task_dict["description"], adversarial,
                )
                task_dict.setdefault("metadata", {})["plan_critique_verdict"] = \
                    adversarial.verdict
                task_dict["metadata"]["plan_critique_iterations"] = \
                    str(adversarial.iterations)
        elif _should_run_plan_critique(self.config, task_dict):
            # Degraded: tag task so post-mortem can tell it's unreviewed
            task_dict.setdefault("metadata", {})["plan_critique_verdict"] = \
                "degraded_skipped"

    async def _apply_plan_critique_batch(
        self,
        items: list[tuple[str, dict]],
        max_concurrent: int = 4,
    ) -> None:
        """v131: run plan-critique for many subtasks concurrently.

        Replaces serial ``await _apply_plan_critique_to_task`` loops at
        the fix-round dispatch sites.  Each adversarial loop is
        independent (different subtask, different agent_repo) so they
        can run in parallel.  v130 evidence: 9 failed nodes in round
        491 took ~26 min serially because each plan-critique averages
        ~120s (planner + critic prose + formatter + arbiter).  With
        max_concurrent=4 this drops to ~6-8 min.

        max_concurrent is intentionally small — concurrent ClaudeRunner
        subprocesses + DashScope API calls have a finite throughput
        ceiling, and the formatter (Pass 2) shares the same model.
        4 concurrent is a safe default for the qwen3.5-plus quota
        observed in production rounds.

        Mutates task_dict objects in place; preserves all
        per-task semantics (tracker recording, verdict tagging,
        degraded_skipped fallback).
        """
        if not items:
            return
        sem = asyncio.Semaphore(max(1, int(max_concurrent)))

        async def _one(agent_id: str, task_dict: dict) -> None:
            async with sem:
                try:
                    await self._apply_plan_critique_to_task(
                        agent_id, task_dict,
                    )
                except Exception as exc:
                    # B+ T3: print full traceback for diagnosis.
                    # 1ed6bfa7 实证 R3 12 条 "'list' object has no
                    # attribute 'get'" 全部吞栈,无法定位是哪个 .get()
                    # 在 _inject_plan_critique_result / mitigations
                    # path 上踩到 list. 保留 silent skip 语义
                    # (warning 级,不破坏 fix-round dispatch).
                    import traceback as _tb
                    logger.warning(
                        "[v131] plan-critique batch item failed for %s: %s\n%s",
                        agent_id, exc, _tb.format_exc(),
                    )

        await asyncio.gather(
            *[_one(aid, td) for aid, td in items],
            return_exceptions=False,
        )

    # ------------------------------------------------------------------
    # Continuous Roundtable: fix round (agents stay alive)
    # ------------------------------------------------------------------

    async def _execute_fix_round(
        self,
        fix_graph_data: dict,
        agent_configs: list[dict],
        llm_config: dict,
        acceptance_feedback: list[str] | None,
        round_num: int,
    ) -> dict[str, Any]:
        """Execute a fix round without restarting agents.

        Agents are still running from the previous round.  This method:
        1. Runs an optional fix-consensus among agents
        2. Pushes fix tasks to running agents' boards
        3. Waits for completion
        4. Re-merges into delivery
        5. Re-starts services
        6. Re-runs acceptance

        Args:
            fix_graph_data: Graph containing only failed requirements.
            agent_configs: Agent configuration list (for config_map).
            llm_config: LLM configuration dict.
            acceptance_feedback: Feedback strings from previous round.
            round_num: Current round number.

        Returns:
            Round result dict (same schema as ``_execute_single_round``).
        """
        from hivecore_core.ones.task_board import TaskItem

        self.config["_current_round"] = round_num
        self._current_round = round_num

        round_result: dict[str, Any] = {
            "round": round_num,
            "execution_ok": False,
            "success": False,
            "outputs": [],
            "acceptance": {},
            "files": [],
            "s3_keys": {},
        }

        # Inject feedback into config
        self.config["acceptance_feedback"] = acceptance_feedback
        self.config["_incremental_round"] = True
        # v126 T11: populate passed_reqs_snapshot from prior acceptance
        # so plan-critique critic has real attack targets (otherwise
        # the critic prompt ends up with "(no passed reqs yet)" and
        # the adversarial premise collapses to a no-op).
        from orchestration._passed_reqs_snapshot import (
            build_passed_reqs_snapshot,
        )
        prev_am = self.config.get("_prev_acceptance_map") or {}
        self.config["_passed_reqs_snapshot"] = build_passed_reqs_snapshot(
            prev_am,
        )
        # v126 T9: fresh tracker per fix round
        self._plan_critique_tracker = _PlanCritiqueDegradationTracker()
        # v126 T10: load regression playbook for plan-critique
        from orchestration._regression_playbook import load_playbook
        override = self.config.get("regression_playbook_path")
        self.config["_regression_playbook"] = load_playbook(override)

        self.sse.on_progress(
            phase="fix_round",
            message=(
                f"[Round {round_num}] Fix round — agents still alive, "
                "pushing fix tasks..."
            ),
        )

        # --- Step 1: Fix consensus — agents discuss who fixes what ---
        nodes = fix_graph_data.get("nodes", [])
        work_nodes = [
            n for n in nodes
            if not (n.get("metadata", {}) or {}).get("is_scaffold")
        ]
        config_map = {c["agent_id"]: c for c in agent_configs}

        consensus_plans: dict[str, dict] | None = None
        # Run consensus when multiple non-MCP agents exist, even for
        # a single failed requirement — the original agent may not be
        # the right one to fix a cross-cutting issue.
        non_mcp_agents = [
            aid for aid in self._agent_instances if "mcp" not in aid
        ]
        if len(non_mcp_agents) > 1 and work_nodes:
            # Inject original repo layout into acceptance_feedback
            # so Manager preserves it instead of re-splitting.
            fix_feedback = list(acceptance_feedback or [])
            original_consensus = self.config.get("_original_consensus")
            if original_consensus and original_consensus.get("repos"):
                repos_desc = json.dumps(
                    original_consensus["repos"],
                    ensure_ascii=False,
                )[:1000]
                fix_feedback.insert(0, (
                    "**仓库分配和技术栈已锁定（不可修改）**：" + repos_desc
                    + "\nFix round 禁止修改仓库拆分和技术栈。"
                    "每个仓库的 framework 字段即为必须使用的技术栈，"
                    "禁止更换（如 Vue 不能换 React，Express 不能换 Koa）。"
                    "每个 Agent 只修复属于自己仓库的代码。"
                ))
                logger.info(
                    "[FixRound] Injected locked repo layout: %d repos",
                    len(original_consensus["repos"]),
                )

            # ── Lock contracts: inject existing contracts into feedback
            # so fix round consensus preserves API paths instead of
            # re-inventing them.
            contracts_dir = os.path.join(self._shared_dir, "contracts")
            if os.path.isdir(contracts_dir):
                _contract_files = []
                for _cf in sorted(os.listdir(contracts_dir)):
                    _cfp = os.path.join(contracts_dir, _cf)
                    if os.path.isfile(_cfp) and _cf.endswith(
                        (".json", ".md"),
                    ):
                        try:
                            with open(_cfp, encoding="utf-8") as _f:
                                _contract_files.append(
                                    f"### {_cf}\n{_f.read()[:2000]}"
                                )
                        except Exception:
                            pass
                if _contract_files:
                    _contracts_text = "\n\n".join(_contract_files)[:6000]
                    fix_feedback.insert(1, (
                        "**API 契约已锁定（不可修改)**：以下是当前有效的"
                        "API 契约，fix round 必须严格按这些路径和格式实现,"
                        "**禁止更改 API 路径、字段名或请求/响应格式**。\n\n"
                        + _contracts_text
                    ))
                    logger.info(
                        "[FixRound] Injected locked contracts: %d file(s)",
                        len(_contract_files),
                    )

            # ── Lock PASS requirements + surface regressions ─────
            # Agents need to know which requirements already pass so
            # they don't touch the code supporting them, and which
            # ones regressed so they can prioritise rolling back the
            # breaking change rather than adding more fixes on top.
            prev_am = self.config.get("_prev_acceptance_map") or {}
            if prev_am:
                prev_per_req = prev_am.get("per_requirement", {}) or {}
                pass_req_ids = [
                    rid for rid, data in prev_per_req.items()
                    if isinstance(data, dict) and (
                        data.get("passed")
                        or (
                            isinstance(data.get("score"), (int, float))
                            and data["score"] >= 0.9
                        )
                    )
                ]
                if pass_req_ids:
                    fix_feedback.insert(2, (
                        "**上轮已通过的需求（禁止破坏其对应代码/行为）**: "
                        + ", ".join(sorted(pass_req_ids))
                        + "\n本轮修复时，如果改动会影响到这些需求相关的"
                        "文件/接口，请先评估是否真的需要动——优先**只动**"
                        "本轮失败的需求相关代码。若必须改动已通过需求相关"
                        "的代码，结束前必须 curl/Playwright 回归验证该需求"
                        "仍能工作。"
                    ))
                    logger.info(
                        "[FixRound] Locked PASS requirements: %d",
                        len(pass_req_ids),
                    )
                regression = prev_am.get("regression") or {}
                regressed = regression.get("regressed_reqs") or []
                if regressed:
                    fix_feedback.insert(3, (
                        "**⚠️ 上一轮引入了回归（本轮必须优先修复）**: "
                        + ", ".join(regressed)
                        + "\n这些需求在更早的轮次曾经通过，本轮回归失败。"
                        "先用 git log 找到破坏它们的那次提交，考虑 revert"
                        "或精确复原相关逻辑，而不是在错误的基础上继续改。"
                        f"分数变化: {regression.get('prev_score')} → "
                        f"{regression.get('cur_score')}."
                    ))
                    logger.info(
                        "[FixRound] Highlighted %d regressed req(s)",
                        len(regressed),
                    )
                # B2: inject pending_for_next_round from previous
                # acceptance (fullstack / cross-service issues that
                # Roundtable couldn't route to a single agent).
                pending = prev_am.get("pending_for_next_round") or []
                if pending:
                    pend_block = "\n".join(
                        f"- [{p.get('rid', '?')}] "
                        f"{(p.get('reason') or '')[:200]}"
                        for p in pending[:20]
                    )
                    fix_feedback.insert(4, (
                        "**上一轮 Roundtable 跳过的跨角色问题（本轮"
                        "consensus 必须重新分配并处理）**：\n"
                        + pend_block
                    ))
                    logger.info(
                        "[FixRound] Surfaced %d deferred issue(s) "
                        "to consensus",
                        len(pending),
                    )
            _, consensus_plans = await self._run_consensus(
                work_nodes, config_map, llm_config,
                acceptance_feedback=fix_feedback,
            )

        # --- Step 2: Build per-agent fix tasks ---
        all_outputs: list[dict] = []
        completed: set[str] = set()

        # Reset task boards for the new round
        self.task_board.global_tasks.clear()
        self.task_board.agent_boards.clear()
        self._subtask_to_reqs.clear()
        self._req_to_subtasks.clear()

        agent_tasks_map: dict[str, list[dict]] = {}
        # v131: collect (agent_id, task_dict) pairs for batched concurrent
        # plan-critique after both dispatch branches finish building the
        # task list (v130 evidence: serial await took ~26 min for 9
        # nodes; batched async drops it to ~6-8 min).
        _pending_critique: list[tuple[str, dict]] = []

        if consensus_plans:
            # ── Consensus-driven: agents planned their own subtasks ──
            # Each agent proposed subtasks with parent_requirements and
            # file paths.  Use these plans directly instead of
            # broadcasting all failed requirements to all agents.
            logger.info(
                "Fix round: using consensus plans from %d agent(s)",
                len(consensus_plans),
            )
            for aid, plan_data in consensus_plans.items():
                if aid not in self._agent_instances:
                    continue
                cfg = config_map.get(aid, {})
                role = cfg.get("role", aid)
                subtasks = plan_data.get("subtasks", [])
                for st in subtasks:
                    st_id = st.get("id", f"fix-{aid}")
                    st_desc = st.get("description", "")
                    parent_reqs = st.get("parent_requirements", [])
                    files = st.get("files", [])
                    # Track subtask → requirement mapping
                    for pr in parent_reqs:
                        self._subtask_to_reqs.setdefault(
                            st_id, set(),
                        ).add(pr)
                        self._req_to_subtasks.setdefault(
                            pr, set(),
                        ).add(st_id)
                    task_item = TaskItem(
                        task_id=st_id,
                        description=st_desc,
                        metadata={
                            "files": ",".join(files),
                            "parent_requirements": ",".join(parent_reqs),
                        },
                    )
                    self.task_board.assign_task_to_agent(
                        task_item, aid, role,
                    )
                    # v151 — file-scope lock: explicitly list the files
                    # this fix subtask is allowed to edit.  Worker must
                    # NOT touch other files.  Round 335 RCA: fix round
                    # changes to file A frequently broke unrelated reqs
                    # whose code lived in file B because worker
                    # "improved" adjacent code while it was open.
                    # Locking the editable set forces stop-energy.
                    file_lock = ""
                    if files:
                        flist = "\n".join(f"  - `{f}`" for f in files)
                        file_lock = (
                            "\n\n## 🔒 文件范围锁定 (必须遵守)\n\n"
                            "**只允许编辑以下文件**, 修改任何"
                            "其他文件 = task 失败:\n\n"
                            f"{flist}\n\n"
                            "如果你认为修复需要改其他文件,**先停下**,"
                            "用 ROLLBACK 标识 task 并在 description "
                            "里说明,等下一轮 consensus 重新分配范围。"
                            "**不要**自由发挥扩大改动范围 —— 这是"
                            "335 round 反复 R3→R4 回归的根因。\n"
                        )
                    task_dict = {
                        "task_id": st_id,
                        "description": (
                            "执行 /fix 修复以下失败需求：\n\n"
                            + st_desc
                            + file_lock
                        ),
                        "status": "pending",
                    }
                    # v131: defer plan-critique to batched concurrent run
                    _pending_critique.append((aid, task_dict))
                    agent_tasks_map.setdefault(aid, []).append(task_dict)
        else:
            # ── Fallback: use original graph assignments ─────────────
            # No consensus available (single agent or consensus failed).
            # Route each failed requirement back to its original agent.
            logger.info(
                "Fix round: no consensus plans, using original "
                "agent assignments",
            )
            # Single non-MCP agent fallback: when only one agent is alive,
            # any node missing ``assigned_agent_ids`` is unambiguously
            # owned by that agent. Before this fallback, single-agent
            # fix rounds collapsed because the failed nodes inherited
            # from acceptance feedback often carry no agent assignment
            # → ``agent_tasks_map`` ended up empty → "no outputs
            # collected (all agents failed)" → fix-round break, even
            # though there was nothing inherently wrong with the run.
            _single_agent_fallback = (
                non_mcp_agents[0]
                if len(non_mcp_agents) == 1
                else None
            )

            def _resolve_aids(raw_aids: list[str]) -> list[str]:
                if raw_aids:
                    return raw_aids
                if _single_agent_fallback:
                    return [_single_agent_fallback]
                return []

            for node in nodes:
                nid = node.get("node_id", "")
                req_text = node.get("requirement", "")
                if isinstance(req_text, dict):
                    req_text = (
                        req_text.get("description")
                        or req_text.get("notes")
                        or str(req_text)
                    )
                agent_ids = _resolve_aids(
                    node.get("assigned_agent_ids")
                    or node.get("agent_ids")
                    or []
                )
                for aid in (agent_ids or ["unassigned"]):
                    meta = node.get("metadata", {}) or {}
                    role = meta.get("agent_name", aid)
                    task_item = TaskItem(
                        task_id=nid, description=req_text,
                    )
                    self.task_board.assign_task_to_agent(
                        task_item, aid, role,
                    )

            for node in work_nodes:
                nid = node.get("node_id", "")
                aids = _resolve_aids(
                    node.get("assigned_agent_ids")
                    or node.get("agent_ids")
                    or []
                )
                req_text = node.get("requirement", "")
                if isinstance(req_text, dict):
                    req_text = (
                        req_text.get("description")
                        or req_text.get("notes")
                        or str(req_text)
                    )
                for agent_id in aids:
                    if (
                        not agent_id
                        or agent_id not in self._agent_instances
                    ):
                        continue
                    task_dict = {
                        "task_id": nid,
                        "description": (
                            "执行 /fix 修复以下失败需求：\n\n"
                            + req_text
                        ),
                        "status": "pending",
                    }
                    # v131: defer plan-critique to batched concurrent run
                    _pending_critique.append((agent_id, task_dict))
                    agent_tasks_map.setdefault(agent_id, []).append(
                        task_dict,
                    )

        # v131: batch concurrent plan-critique across all collected
        # subtasks. Replaces the serial await loops above; each subtask's
        # adversarial gate runs in parallel up to max_concurrent=4.
        if _pending_critique:
            logger.info(
                "[v131] Running plan-critique for %d subtask(s) "
                "concurrently (max_concurrent=4)",
                len(_pending_critique),
            )
            _pc_t0 = time.monotonic()
            await self._apply_plan_critique_batch(
                _pending_critique, max_concurrent=4,
            )
            logger.info(
                "[v131] Plan-critique batch done in %.1fs",
                time.monotonic() - _pc_t0,
            )

        # Append verify+deliver to each agent's fix tasks — inline
        # key steps so the agent executes them directly.
        for aid, task_list in agent_tasks_map.items():
            if task_list:
                task_list.append({
                    "task_id": f"{aid}/fix-verify-deliver",
                    "description": (
                        "修复完成后，执行以下验证和交付步骤：\n\n"
                        "## Step 1: 更新 startup manifest\n\n"
                        "更新仓库根目录的 `startup_manifest.json`"
                        "（格式：`{\"services\": [{\"name\",\"install\","
                        "\"start\",\"port\",\"health\"}]}`）。\n\n"
                        "## Step 2: 重新构建并启动服务\n\n"
                        "```bash\n"
                        "fuser -k {port}/tcp 2>/dev/null || true\n"
                        "sleep 1\n"
                        "# 执行 install + build（如果有）\n"
                        "stdbuf -oL -eL nohup {start_cmd} > /tmp/svc-test.log 2>&1 &\n"
                        "sleep 3\n"
                        "curl -sf http://localhost:{port}{health}\n"
                        "```\n"
                        "**验证通过后保持服务运行。**\n\n"
                        "## Step 2.5: 端点完整性检查\n\n"
                        "读取 `/workspace/shared/contracts/api_spec.json` "
                        "（如存在），对你实现的每个端点跑 curl。"
                        "返回 200/400/401 都算 OK，**404 或 connection "
                        "refused 必须修复再提交**。前端则 "
                        "`curl http://localhost:{port}/` 验证 HTML 返回"
                        "含预期关键词。\n\n"
                        "## Step 3: 提交并推送代码\n\n"
                        "```bash\n"
                        "git add -A && git commit -m 'fix: 修复验收问题'\n"
                        "git pull --no-rebase origin main\n"
                        "git push origin main\n"
                        "```\n"
                        "push 失败则 pull 后重试，最多 3 次。"
                    ),
                    "status": "pending",
                })

        # Clear previous round's completed tasks from agent boards
        # to prevent task ID conflicts (e.g. req-1667 from round N
        # still exists as "completed" when round N+1 pushes the same ID).
        clear_coros = []
        for aid in agent_tasks_map:
            inst = self._agent_instances.get(aid)
            if inst:
                clear_coros.append(
                    self.executor.clear_agent_board(inst.url)
                )
        if clear_coros:
            await asyncio.gather(*clear_coros, return_exceptions=True)
            logger.info(
                "Fix round: cleared boards for %d agent(s)", len(clear_coros),
            )

        # Push tasks to agents
        push_coros = []
        for aid, task_list in agent_tasks_map.items():
            inst = self._agent_instances.get(aid)
            if inst:
                push_coros.append(
                    self.executor.push_tasks_to_agent(inst.url, task_list)
                )
        if push_coros:
            push_results = await asyncio.gather(
                *push_coros, return_exceptions=True,
            )
            push_ok = sum(
                1 for r in push_results
                if r is not None and not isinstance(r, Exception)
            )
            logger.info(
                "Fix round: pushed tasks to %d/%d agent(s)",
                push_ok, len(push_coros),
            )
            if push_ok == 0 and agent_tasks_map:
                logger.error(
                    "Fix round: all %d agent(s) unreachable — "
                    "cannot push fix tasks",
                    len(agent_tasks_map),
                )
                round_result["execution_ok"] = False
                round_result["skill_install_report"] = self._build_skill_install_report()
                return round_result

        # --- Step 3: Trigger execution + wait for completion ---
        async def _on_fix_task_complete(
            board_task_id: str, data: dict,
        ) -> None:
            completed.add(board_task_id)
            self.sse.on_topology_update(board_task_id, "completed")
            if board_task_id in self.task_board.global_tasks:
                self.task_board.global_tasks[board_task_id].complete(
                    str(data.get("output", ""))[:200]
                )
            all_outputs.append({
                "node_id": board_task_id,
                "agent_role": agent_tasks_map.get(board_task_id, [{}])[0].get(
                    "task_id", ""
                ) if board_task_id in agent_tasks_map else "",
                "success": True,
                "output_text": str(data.get("output", ""))[:10_000],
                "artifacts": [],
                "usage": data.get("usage", {}),
                "error": "",
            })
            self._accumulate_usage(data.get("usage", {}))

        async def _on_fix_task_failed(
            board_task_id: str, data: dict,
        ) -> None:
            self.sse.on_topology_update(board_task_id, "failed")
            if board_task_id in self.task_board.global_tasks:
                self.task_board.global_tasks[board_task_id].fail(
                    str(data.get("error", ""))[:200]
                )
            all_outputs.append({
                "node_id": board_task_id,
                "agent_role": "",
                "success": False,
                "output_text": "",
                "artifacts": [],
                "usage": data.get("usage", {}),
                "error": str(data.get("error", ""))[:2000],
            })
            self._accumulate_usage(data.get("usage", {}))

        board_coros = []
        for aid in agent_tasks_map:
            inst = self._agent_instances.get(aid)
            if not inst:
                continue
            context = self._build_context(
                {"requirement": self.requirement, "metadata": {}},
                self.requirement,
                all_outputs,
            )
            board_coros.append(
                self.executor.execute_board(
                    agent_url=inst.url,
                    agent_role=inst.role,
                    context=context,
                    on_task_complete=_on_fix_task_complete,
                    on_task_failed=_on_fix_task_failed,
                    agent_id=aid,
                )
            )

        if board_coros:
            gather_results = await asyncio.gather(
                *board_coros, return_exceptions=True,
            )
            # Process gather results — each is either an execute_board
            # return dict or an Exception.  For exceptions, synthesise
            # a failed output so the orchestrator has visibility.
            for i, res in enumerate(gather_results):
                if isinstance(res, Exception):
                    agent_id = list(agent_tasks_map.keys())[i] if i < len(agent_tasks_map) else f"agent-{i}"
                    logger.error(
                        "Fix round: agent %s board execution raised %s: %s",
                        agent_id, type(res).__name__, res,
                    )
                    all_outputs.append({
                        "node_id": agent_id,
                        "agent_role": agent_id,
                        "success": False,
                        "output_text": "",
                        "artifacts": [],
                        "usage": {},
                        "error": f"{type(res).__name__}: {res}",
                    })
                elif isinstance(res, dict):
                    # execute_board returned normally but may have
                    # partially succeeded — promote its task_results
                    # into all_outputs if callbacks weren't triggered.
                    if not any(
                        r.get("success") for r in res.get("task_results", [])
                    ) and res.get("error"):
                        all_outputs.append({
                            "node_id": res.get("agent_role", ""),
                            "agent_role": res.get("agent_role", ""),
                            "success": False,
                            "output_text": "",
                            "artifacts": [],
                            "usage": res.get("usage", {}),
                            "error": res.get("error", ""),
                        })

        # Post-board verify fallback for fix round
        if board_coros and self._use_delivery_repo:
            fix_board_agents = list(agent_tasks_map.keys())
            fix_config_map = {}
            for _aid in fix_board_agents:
                _inst = self._agent_instances.get(_aid)
                fix_config_map[_aid] = {
                    "role": _inst.role if _inst else _aid,
                }
            await self._post_board_verify_fallback(
                fix_board_agents, fix_config_map,
            )

        round_result["outputs"] = all_outputs
        failed = [o for o in all_outputs if not o.get("success")]
        succeeded = [o for o in all_outputs if o.get("success")]

        # If some agents succeeded, consider the round executable
        # even if others failed — partial progress is better than
        # discarding all work.
        if succeeded:
            round_result["execution_ok"] = True
        elif not all_outputs:
            # No outputs at all — gather produced only exceptions
            logger.error("Fix round: no outputs collected (all agents failed)")
            round_result["acceptance"] = {
                "status": "failed",
                "score": 0,
                "recommendations": [
                    "Fix round: all agent board executions failed "
                    "(possible timeout or connection error)"
                ],
            }
            round_result["skill_install_report"] = self._build_skill_install_report()
            return round_result
        else:
            # All outputs are failures
            round_result["acceptance"] = {
                "status": "failed",
                "score": 0,
                "recommendations": [
                    f"Fix round: all tasks failed"
                ],
            }
            round_result["skill_install_report"] = self._build_skill_install_report()
            return round_result
        service_url: str | None = None

        # --- Step 4: Re-merge into delivery ---
        if self._use_delivery_repo:
            self.sse.on_topology_update("accept-main", "running")
            self.sse.on_progress(
                phase="merging",
                message=f"[Round {round_num}] Re-merging delivery...",
            )
            self.workspace.ensure_all_pushed()

            delivery_dir = self.workspace.clone_for_acceptance(
                "/workspace/delivery"
            )
            self.workspace.repo_dir = delivery_dir

            # --- Step 5: Collect Agent service URLs ---
            if not self.skip_acceptance:
                service_url = await self._collect_agent_service_urls()

        # --- Step 6: Re-run acceptance ---
        if self.skip_acceptance:
            acceptance = {
                "status": "skipped", "score": 1.0, "recommendations": [],
            }
        else:
            self.sse.on_progress(
                phase="acceptance",
                message=f"[Round {round_num}] Re-running acceptance...",
            )
            # ── Pre-acceptance integration check (re-run) ────
            try:
                _consensus2 = self.config.get("_original_consensus") or {}
                _pre_issues2 = await self._pre_acceptance_check(
                    _consensus2, service_url,
                )
                if _pre_issues2 and self._agent_instances:
                    logger.warning(
                        "[PreCheck] re-run: %d issue(s), micro-fix",
                        len(_pre_issues2),
                    )
                    _micro_fix_ok2 = await self._send_precheck_fixes(
                        _pre_issues2,
                        llm_config,
                        consensus=_consensus2,
                        service_url=service_url,
                    )
                    if not _micro_fix_ok2:
                        # v110: no longer env_failed early exit —
                        # issues already stashed in
                        # self._pending_precheck_env_issues; LLM
                        # Acceptance sees them as hints and emits
                        # targeted action_items.
                        logger.warning(
                            "[PreCheck] re-run: micro-fix could not "
                            "resolve %d issue(s); proceeding to LLM "
                            "Acceptance with issues stashed as hints.",
                            len(_pre_issues2),
                        )
                    service_url, _ = await self._start_services()
            except Exception as _pre_exc2:
                logger.warning(
                    "[PreCheck] re-run failed (non-fatal): %s", _pre_exc2,
                )

            acceptance_config = self.config.get("acceptance_llm_config")
            if acceptance_config and acceptance_config.get("anthropic_api_key"):
                acceptance_llm = dict(llm_config)
                acceptance_llm.update(acceptance_config)
            else:
                acceptance_llm = llm_config
            acceptance = await self._run_acceptance(
                acceptance_llm, service_url=service_url,
            )
            # Accumulate acceptance token usage with the acceptance model
            accept_model = acceptance_llm.get("model", "")
            self._accumulate_usage(
                acceptance.get("usage", {}), model=accept_model,
            )
            # v115-2b: propagate task failures from retry exhaustion to next
            # consensus R1 for explicit LLM re-planning
            if self._task_failures:
                acceptance["prior_failures"] = list(self._task_failures)
                logger.info(
                    "[v115-2b] propagating %d prior_failures to acceptance",
                    len(self._task_failures),
                )
                self._last_accept_prior_failures = list(self._task_failures)
                self._task_failures = []

        self.sse.on_topology_update("accept-main", "completed")
        self._merge_port_mismatch_into_acceptance(acceptance)
        round_result["acceptance"] = acceptance
        score = acceptance.get("score", 0)

        # Upload artifacts
        self.sse.on_topology_update("deliver-main", "running")
        self.sse.on_progress(
            phase="uploading",
            message=f"[Round {round_num}] Uploading artifacts...",
        )

        upload_dir = self.workspace.repo_dir
        build_dir = self._build_frontend_if_needed(upload_dir)

        if self._use_delivery_repo:
            files = self.workspace.list_files(upload_dir)
        else:
            files = self.workspace.list_merged_files()

        s3_keys, file_details = await self._upload_to_s3(files)

        if build_dir:
            built_files = self.workspace.list_files(build_dir)
            built_keys, built_details = await self._upload_to_s3(
                built_files,
                base_dir=build_dir,
                path_prefix="frontend/",
            )
            s3_keys.update(built_keys)
            file_details.extend(built_details)
            files.extend([
                {"path": f"frontend/{bf['path']}", "size": bf.get("size", 0)}
                for bf in built_files
            ])

        round_result["files"] = files
        round_result["s3_keys"] = s3_keys
        round_result["file_details"] = file_details
        self.sse.on_topology_update("deliver-main", "completed")

        round_result["success"] = (
            acceptance.get("status") in ("passed", "skipped")
            or score >= self.ACCEPTANCE_THRESHOLD
        )

        # B.7b (D8): surface per-agent skill install diagnostics
        round_result["skill_install_report"] = self._build_skill_install_report()

        return round_result

    # ------------------------------------------------------------------
    # B.7b: skill-install report aggregation (D8 diagnosability)
    # ------------------------------------------------------------------

    def _build_skill_install_report(self) -> dict:
        """Aggregate per-agent skill install reports into a round-level summary.

        Note:
            ``_skill_install_reports`` is populated once per orchestrator
            instance (Phase A-1.6 + Phase B.2-skills) and lives across all
            rounds in the same run. This method returns the same snapshot
            on every round's completion — by design, since the orchestrator
            runs one project end-to-end. If a future flow refreshes the
            home volumes between rounds, it must also reset this dict.

        Returns:
            `dict` with keys:

              - ``by_agent`` (dict[str, dict]): the raw per-agent reports
                stored in ``self._skill_install_reports``.
              - ``missing_skills_union`` (list[str]): sorted union of all
                missing skill names across agents (no duplicates).
              - ``failed_skills_union`` (list[str]): sorted union of all
                failed skill names across agents (no duplicates).

        If no agents have reports (e.g. non-sidecar mode), returns an
        empty structure with empty unions — never None.
        """
        reports = self._skill_install_reports or {}
        missing: set[str] = set()
        failed: set[str] = set()
        for _aid, _report in reports.items():
            for sname in _report.get("missing_skills", []) or []:
                missing.add(sname)
            for sname in _report.get("failed_skills", []) or []:
                failed.add(sname)
        return {
            "by_agent": dict(reports),
            "missing_skills_union": sorted(missing),
            "failed_skills_union": sorted(failed),
            # P-G.4 Task 7 additions: surface the outcome of the
            # user-consent gate (defensive getattr — keeps the early
            # smoke path safe before __init__ finishes).
            "approved_skills": list(
                getattr(self, "_approved_skills", []) or []
            ),
            "rejected_skills": list(
                getattr(self, "_rejected_skills_for_round", []) or []
            ),
            # P-G.5 Task 8 additions: surface the outcome of the
            # auto-create branch.  ``created_skills`` is just names;
            # ``failed_create_skills`` keeps the per-spec failure
            # reason so the UI/log readers can debug.
            #
            # Phase B (Task 16): for SEMANTIC_DUPLICATE entries we also
            # carry ``similar_to`` / ``judge_reason`` / ``suggestion``
            # back to the R4 LLM tool loop so it can decide whether to
            # switch source=catalog or rename in the next iteration.
            "created_skills": list(
                getattr(self, "_created_skills_for_round", []) or []
            ),
            "failed_create_skills": [
                {
                    'name': f['name'],
                    'reason': f.get('reason', ''),
                    **(
                        {
                            'similar_to': f.get('similar_to', {}),
                            'judge_reason': f.get('judge_reason', ''),
                            'suggestion': f.get('suggestion', ''),
                        }
                        if f.get('reason') == 'SEMANTIC_DUPLICATE'
                        else {}
                    ),
                }
                for f in (
                    getattr(self, "_failed_create_skills_for_round", []) or []
                )
            ],
        }

    async def _cleanup_round(
        self,
        *,
        preserve_code: bool = False,
        keep_agents: bool = False,
    ) -> None:
        """Clean up between retry rounds.

        Args:
            preserve_code: If True, keep the merged code on main and only
                clean up worktrees/agents. Agents in the next round work
                on top of existing code (incremental fix). If False,
                delete everything and start from scratch.
            keep_agents: If True, do **not** stop agent processes or
                clear ``_agent_instances``.  Used in continuous-roundtable
                mode so fix rounds can push tasks to still-running agents.
        """
        if not keep_agents:
            # Stop all running agent processes
            instances = list(self._agent_instances.values())
            if instances and not self._sidecar_mode:
                await self.launcher.stop_all(instances)
            self._agent_instances.clear()

            # Reset launcher port counter
            self.launcher._next_port = self.launcher.base_port
        else:
            logger.info(
                "Continuous roundtable: keeping %d agent(s) alive",
                len(self._agent_instances),
            )

        if self._use_delivery_repo:
            # Never delete agent clones — agents continue working in them
            # across rounds. Only wipe delivery repos for a clean re-merge.
            logger.info(
                "Keeping %d agent clone(s) for next round",
                len(self.workspace._clones),
            )
            if preserve_code:
                # Delivery repos retain all pushed commits — no action needed
                self.config["_incremental_round"] = True
                # v126 T11: populate passed_reqs_snapshot from prior acceptance
                from orchestration._passed_reqs_snapshot import (
                    build_passed_reqs_snapshot,
                )
                prev_am = self.config.get("_prev_acceptance_map") or {}
                self.config["_passed_reqs_snapshot"] = (
                    build_passed_reqs_snapshot(prev_am)
                )
                # v126 T9: fresh tracker per fix round
                self._plan_critique_tracker = _PlanCritiqueDegradationTracker()
                # v126 T10: load regression playbook for plan-critique
                from orchestration._regression_playbook import load_playbook
                override = self.config.get("regression_playbook_path")
                self.config["_regression_playbook"] = load_playbook(override)
                logger.info("Incremental retry: delivery repos preserved")
            else:
                self.config.pop("_incremental_round", None)
                self.workspace.cleanup_delivery_repos()
                logger.info("Full retry: delivery repos wiped")
        else:
            # Legacy worktree mode
            if not keep_agents:
                self.workspace.cleanup()
            if preserve_code:
                self.config["_incremental_round"] = True
                # v126 T11: populate passed_reqs_snapshot from prior acceptance
                from orchestration._passed_reqs_snapshot import (
                    build_passed_reqs_snapshot,
                )
                prev_am = self.config.get("_prev_acceptance_map") or {}
                self.config["_passed_reqs_snapshot"] = (
                    build_passed_reqs_snapshot(prev_am)
                )
                # v126 T9: fresh tracker per fix round
                self._plan_critique_tracker = _PlanCritiqueDegradationTracker()
                # v126 T10: load regression playbook for plan-critique
                from orchestration._regression_playbook import load_playbook
                override = self.config.get("regression_playbook_path")
                self.config["_regression_playbook"] = load_playbook(override)
                logger.info("Incremental retry: preserving code on main branch")
            else:
                self.config.pop("_incremental_round", None)
                import shutil
                if os.path.exists(self.workspace.repo_dir):
                    shutil.rmtree(self.workspace.repo_dir)
                os.makedirs(self.workspace.repo_dir, exist_ok=True)
                logger.info("Full retry: repo wiped for fresh start")

        # Reset agent-level plans and subtask mappings for re-planning.
        self.task_board.global_tasks.clear()
        self.task_board.agent_boards.clear()
        self._subtask_to_reqs.clear()
        self._req_to_subtasks.clear()

    # ------------------------------------------------------------------
    # Regression recovery: per-req file revert
    # ------------------------------------------------------------------

    def _revert_regressed_req_files(
        self,
        regressed_reqs: list[str],
        prev_per_req: dict,
        action_items: dict | None = None,
    ) -> None:
        """Revert files implementing regressed reqs to ``best`` tag.

        When a requirement was passing in R_{n-1} but failed in R_n,
        the agent likely rewrote or deleted code that previously worked.
        Parse the prev reason/endpoint hints, match them to files under
        each agent's clone, then ``git checkout best -- <file>`` to
        restore the working implementation.  Safe fallback: if no match,
        does nothing — existing whole-checkpoint revert still applies.
        """
        import re as _re
        import subprocess

        # v103 #4: prefer action_items.affected_files (structured)
        # over per_req.reason regex (lossy on generic text).
        hints: set[str] = _extract_hints_from_action_items(
            regressed_reqs, action_items or {},
        )

        # Fallback: regex over prev_per_req.reason when action_items
        # produced nothing for these reqs.
        if not hints:
            for rid in regressed_reqs:
                prev = prev_per_req.get(rid)
                if not isinstance(prev, dict):
                    continue
                text = (
                    str(prev.get("reason", ""))
                    + " " + str(prev.get("description", ""))
                )
                # URL paths like /api/v1/points/balance
                for m in _re.finditer(
                    r"/[\w\-]+(?:/[\w\-]+)+", text,
                ):
                    hints.add(m.group(0))
                # File-like tokens: *.py, *.ts, *.tsx, *.js, *.vue,
                # plus JVM/native langs (java/kt/go/rs) — must match
                # _AF_FILE_RE in _acceptance.py so both hint sources
                # cover the same extensions.
                for m in _re.finditer(
                    r"[\w\-/.]+\.(?:py|ts|tsx|js|jsx|vue|mjs|cjs"
                    r"|java|kt|go|rs)",
                    text,
                ):
                    hints.add(m.group(0))

        if not hints:
            logger.info(
                "[Regression] No endpoint/file hints extractable from "
                "%d regressed reqs — skipping per-file revert",
                len(regressed_reqs),
            )
            return

        reverted_files: set[str] = set()
        for aid, _inst in self._agent_instances.items():
            if "mcp" in aid:
                continue
            clone_dir = os.path.join(
                self.workspace.worktree_base, f"agent-{aid}",
            )
            if not os.path.isdir(os.path.join(clone_dir, ".git")):
                continue
            # Check if `best` tag exists
            try:
                _check = subprocess.run(
                    ["git", "rev-parse", "best"],
                    cwd=clone_dir, capture_output=True, timeout=5,
                )
                if _check.returncode != 0:
                    continue
            except Exception:
                continue

            # For each hint, find matching tracked files in `best`,
            # then revert them.
            candidate_files: set[str] = set()
            for hint in hints:
                try:
                    # Search tracked files in `best` ref for hint text.
                    res = subprocess.run(
                        ["git", "grep", "-l", hint, "best"],
                        cwd=clone_dir, capture_output=True,
                        text=True, timeout=15,
                    )
                    for line in res.stdout.splitlines():
                        # Format: "best:path/to/file"
                        if ":" in line:
                            fpath = line.split(":", 1)[1]
                            if fpath:
                                candidate_files.add(fpath)
                except Exception:
                    continue

            # B+ T6: glob fallback when git grep produced nothing.
            # 7307377b 实证 R3 — hints 提取出来了但 best ref 里
            # git grep 找不到匹配 (内容改写过). 用 req 的 affected_files
            # 做 file glob 匹配兜底. 只 fallback 不替换, 假阳风险有限.
            # 注: affected_files 是 acceptance LLM 输出的 per-req
            # 文件路径(可含 glob 模式如 'src/pages/Product*.tsx'),
            # 见 _acceptance.py:589 routing 流程也用此字段.
            if not candidate_files:
                files_glob_hints: list[str] = []
                for rid in regressed_reqs:
                    prev = prev_per_req.get(rid)
                    if isinstance(prev, dict):
                        fh = prev.get("affected_files") or []
                        if isinstance(fh, list):
                            files_glob_hints.extend(
                                str(p) for p in fh if isinstance(p, str)
                            )
                if files_glob_hints:
                    glob_matches = _glob_match_in_workspace(
                        clone_dir, files_glob_hints, set(),
                    )
                    if glob_matches:
                        candidate_files.update(glob_matches)
                        logger.info(
                            "[Regression] %s glob fallback found "
                            "%d file(s) via affected_files",
                            aid, len(glob_matches),
                        )

            for fpath in candidate_files:
                try:
                    subprocess.run(
                        ["git", "checkout", "best", "--", fpath],
                        cwd=clone_dir, capture_output=True, timeout=10,
                    )
                    reverted_files.add(f"{aid}:{fpath}")
                except Exception:
                    pass

        if reverted_files:
            logger.info(
                "[Regression] Reverted %d file(s) from best checkpoint "
                "for %d regressed req(s): %s",
                len(reverted_files), len(regressed_reqs),
                ", ".join(sorted(reverted_files))[:300],
            )
        else:
            logger.info(
                "[Regression] Hints extracted but no matching tracked "
                "files in best for %d regressed reqs",
                len(regressed_reqs),
            )

    # ------------------------------------------------------------------
    # Fix graph construction for incremental retry
    # ------------------------------------------------------------------

    def _build_fix_graph_data(
        self,
        original_graph_data: dict,
        acceptance: dict,
    ) -> tuple[dict, list[str]]:
        """Build a reduced graph containing only failed requirements.

        For each failed requirement, the node's ``requirement`` field is
        rewritten to a fix instruction that includes the failure reason.
        Passed requirements are excluded from the graph so agents only
        work on what needs fixing.

        Args:
            original_graph_data: The *original* full graph (not a
                previously reduced one).
            acceptance: Acceptance result dict with ``per_requirement``.

        Returns:
            Tuple of (fix_graph_data, passed_node_ids).
        """
        per_req = acceptance.get("per_requirement", {})
        nodes = original_graph_data.get("nodes", [])
        orig_deps = original_graph_data.get("node_dependencies", {})

        passed_ids: list[str] = []
        failed_nodes: list[dict] = []

        for node in nodes:
            nid = node.get("node_id", "")
            meta = node.get("metadata", {}) or {}

            # Always keep scaffold node
            if meta.get("is_scaffold"):
                failed_nodes.append(node)
                continue

            req_result = per_req.get(nid, {})
            if isinstance(req_result, dict) and req_result.get("passed"):
                passed_ids.append(nid)
            else:
                # Rewrite requirement to fix instruction
                orig_req = node.get("requirement", "")
                if isinstance(orig_req, dict):
                    orig_req = (
                        orig_req.get("description")
                        or orig_req.get("notes")
                        or str(orig_req)
                    )
                reason = (
                    req_result.get("reason", "未通过验收")
                    if isinstance(req_result, dict)
                    else "未通过验收"
                )
                req_score = (
                    req_result.get("score", 0)
                    if isinstance(req_result, dict) else 0
                )
                # Gather specific fix suggestions from checks
                # and recommendations that mention this requirement
                fix_hints: list[str] = []
                for chk in acceptance.get("checks", []):
                    if (
                        isinstance(chk, dict)
                        and not chk.get("passed")
                        and nid in chk.get("reason", "")
                    ):
                        fix_hints.append(chk["reason"][:300])
                for rec in acceptance.get("recommendations", []):
                    if isinstance(rec, str) and nid in rec:
                        fix_hints.append(rec[:300])
                    elif isinstance(rec, str) and (
                        reason[:30] in rec
                        or orig_req[:30] in rec
                    ):
                        fix_hints.append(rec[:300])

                hints_section = ""
                if fix_hints:
                    hints_text = "\n".join(
                        f"- {h}" for h in fix_hints[:5]
                    )
                    hints_section = (
                        f"\n\n验收具体建议：\n{hints_text}"
                    )

                fix_req = (
                    f"[修复] {orig_req}\n\n"
                    f"验收结果 (score={req_score}):\n{reason}"
                    f"{hints_section}\n\n"
                    "修复指引：\n"
                    "1. 根据上述验收反馈和具体建议，定位问题代码\n"
                    "2. 用 Grep/Read 确认文件位置（不要猜）\n"
                    "3. 最小化修改：只改导致异常的代码\n"
                    "4. 修改后**必须重启服务**再用 curl 验证\n"
                    "5. 不要重写无关代码，不要重构目录结构"
                )
                # Keep original agent assignment — each failed
                # requirement goes back to the agent(s) that built it.
                # The consensus planning phase (if enabled) will
                # reassign cross-cutting fixes to the right agents.
                fix_node = {
                    **node,
                    "requirement": fix_req,
                }
                failed_nodes.append(fix_node)

        # Append anti-regression context to EVERY fix node:
        # list which requirements passed so Agent knows what NOT to break.
        if passed_ids:
            passed_summary_parts = []
            for pid in passed_ids:
                p_node = next(
                    (n for n in nodes if n.get("node_id") == pid), None,
                )
                if p_node:
                    p_req = p_node.get("requirement", "")
                    if isinstance(p_req, dict):
                        p_req = (
                            p_req.get("description")
                            or p_req.get("notes")
                            or str(p_req)
                        )
                    passed_summary_parts.append(
                        f"  - [{pid}]: {p_req[:100]}"
                    )
            if passed_summary_parts:
                anti_regression = (
                    "\n\n⚠️ 以下需求已通过验收，修复时不得破坏它们的功能：\n"
                    + "\n".join(passed_summary_parts)
                    + "\n修改共享文件（路由、配置、数据库）时，"
                    "确保已通过需求的行为不变。"
                )
                for fn in failed_nodes:
                    if not (fn.get("metadata", {}) or {}).get("is_scaffold"):
                        fn["requirement"] = fn["requirement"] + anti_regression

        # Edge case: all requirements passed individually but overall
        # score is below threshold (e.g., quality issues, missing UX
        # polish).  Convert acceptance feedback (failed checks +
        # recommendations) into work nodes so they go through the
        # normal consensus flow — agents discuss and self-assign
        # which fixes belong to them, just like the first round.
        work_failed = [n for n in failed_nodes
                       if not (n.get("metadata", {}) or {}).get("is_scaffold")]
        if passed_ids and not work_failed:
            checks = acceptance.get("checks", [])
            recommendations = acceptance.get("recommendations", [])
            failed_checks = [
                c for c in checks
                if isinstance(c, dict) and not c.get("passed", True)
            ]

            # Build individual fix items
            fix_items: list[str] = []
            for c in failed_checks:
                fix_items.append(
                    f"[验收问题] {c.get('name', '')}: {c.get('reason', '')}"
                )
            for r in recommendations:
                if isinstance(r, str) and r.strip():
                    fix_items.append(f"[改进建议] {r}")

            if not fix_items:
                fix_items = ["整体质量需要提高，请review并优化代码"]

            # Convert fix items into work nodes (unassigned) so they
            # go through consensus — agents will self-assign based on
            # their repo/role.  No more hardcoding to first_agent.
            fix_requirement = (
                "验收未通过（所有需求已实现但整体评分不足）。"
                "请根据以下反馈在已有代码基础上修复：\n\n"
                + "\n".join(f"- {item}" for item in fix_items)
            )
            fix_node = {
                "node_id": "fix-acceptance",
                "requirement": fix_requirement,
                "assigned_agent_ids": [],  # unassigned → consensus
                "metadata": {"agent_name": "fix"},
            }
            fix_nodes = [n for n in failed_nodes]  # scaffold
            fix_nodes.append(fix_node)

            logger.info(
                "All requirements passed but score < threshold; "
                "created %d fix tasks from acceptance feedback",
                len(fix_items),
            )
            # Return nodes WITHOUT pre-assignment — the caller's
            # consensus step will let agents discuss and self-assign.
            return {
                **original_graph_data,
                "nodes": fix_nodes,
                "node_dependencies": {
                    "fix-acceptance": ["scaffold"] if any(
                        (n.get("metadata", {}) or {}).get("is_scaffold")
                        for n in fix_nodes
                    ) else [],
                },
            }, passed_ids

        # If nothing passed (or no per_req data), use all nodes
        if not passed_ids:
            logger.info(
                "All requirements failed or no per_requirement data; "
                "fix graph contains all %d nodes", len(nodes),
            )
            # Still rewrite requirements with fix prefix
            return (
                {
                    **original_graph_data,
                    "nodes": failed_nodes,
                },
                [],
            )

        # Filter dependencies to only include remaining node IDs
        remaining_ids = {n.get("node_id", "") for n in failed_nodes}
        fix_deps: dict[str, list[str]] = {}
        for nid, deps in orig_deps.items():
            if nid in remaining_ids:
                fix_deps[nid] = [
                    d for d in deps if d in remaining_ids
                ]

        fix_graph = {
            **original_graph_data,
            "nodes": failed_nodes,
            "node_dependencies": fix_deps,
        }

        logger.info(
            "Fix graph: %d failed nodes (passed: %s)",
            len(failed_nodes),
            ", ".join(passed_ids),
        )
        return fix_graph, passed_ids

    def _get_workspace_file_list(self) -> str:
        """Return a markdown-formatted list of files in the workspace.

        Used in incremental rounds to show agents what code already
        exists so they can fix rather than rewrite.

        Returns:
            Markdown string listing workspace files, or empty string.
        """
        try:
            files = self.workspace.list_files(self.workspace.repo_dir)
        except Exception:
            return ""

        if not files:
            return ""

        lines: list[str] = []
        for f in files[:100]:
            path = f.get("path", "")
            size = f.get("size", 0)
            if size >= 1024:
                size_str = f"{size / 1024:.1f}KB"
            else:
                size_str = f"{size}B"
            lines.append(f"- {path} ({size_str})")

        if len(files) > 100:
            lines.append(f"- ... and {len(files) - 100} more files")

        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Phase A helper: create delivery repos from consensus
    # ------------------------------------------------------------------

    def _write_single_agent_services_json(
        self,
        unique_agents: list[dict[str, str]],
    ) -> None:
        """v106.1 F2 — synthesise services.json for single-agent / no-
        consensus rounds.  Multi-agent rounds hit the richer write path
        inside _run_consensus; this branch covers the case where the
        consensus function returns early (<2 agents) yet agents still
        need a port contract.
        """
        svc_path = os.path.join(self._shared_dir, "services.json")
        if self.config.get("_incremental_round") and os.path.exists(
            svc_path,
        ):
            logger.info("Fix round: preserving existing services.json")
            return
        synth: list[dict] = []
        for info in unique_agents:
            tmpl = info.get("template", "") or ""
            repo_name = _REPO_NAME_BY_TEMPLATE.get(tmpl, "")
            port = _DEFAULT_PORT_BY_TEMPLATE.get(tmpl, 0)
            if not repo_name or not port:
                continue
            aid = info.get("agent_id", "")
            existing = next(
                (r for r in synth if r["name"] == repo_name), None,
            )
            if existing:
                if aid and aid not in existing["agents"]:
                    existing["agents"].append(aid)
            else:
                synth.append({
                    "name": repo_name,
                    "framework": tmpl,
                    "port": port,
                    "agents": [aid] if aid else [],
                })
        if not synth:
            logger.info(
                "v106.1 F2: no usable template, skipping services.json",
            )
            return
        svc_map = {
            r["name"]: {
                "port": r["port"],
                "framework": r["framework"],
                "agents": r["agents"],
            }
            for r in synth
        }
        data = {"services": svc_map, "api_contracts": []}
        os.makedirs(os.path.dirname(svc_path) or ".", exist_ok=True)
        with open(svc_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        logger.info(
            "v106.1 F2: wrote services.json for single-agent round "
            "(%d services)", len(svc_map),
        )

    def _qualify_file_path(self, aid: str, f: str) -> str:
        """v112: 把 bare filename 按 agent's repo 补 prefix。

        Multi-repo 项目里 ``frontend/package.json`` 和
        ``backend/package.json`` 是不同文件；但 agent 的 plan 常只写
        ``package.json``。用 ``_repo_layout`` 找到该 agent 的 owner repo 作
        prefix。已带 ``/`` 的路径不动；无 layout 时保持原样。

        v112 hardening (post Task 6 review):
        - dot-relative paths (``./foo``) 先去掉前缀再判
        - agent 在多个 repo roles 里时记 warning 并保持 bare（避免硬仲裁
          时被误归属到错误 owner）
        """
        # Normalize dot-relative paths so './foo' is treated as bare 'foo'
        f_norm = f[2:] if f.startswith("./") else f
        if "/" in f_norm and not f_norm.startswith("/"):
            return f
        if not self._repo_layout:
            return f
        matching_repos = [
            repo_name for repo_name, roles in self._repo_layout.items()
            if aid in roles
        ]
        if len(matching_repos) > 1:
            logger.warning(
                "[v112] _qualify_file_path: agent %s belongs to multiple "
                "repos %s; keeping bare filename '%s' (avoid mis-attribution)",
                aid, matching_repos, f,
            )
            return f
        if matching_repos:
            return f"{matching_repos[0]}/{f_norm if f.startswith('./') else f}"
        return f

    def _pick_prototype_supplement_agent(
        self, agent_configs: list[dict],
    ) -> str | None:
        """v113-F: pick agent for prototype supplement tasks by priority.

        Priority:
        1. role containing "ui" / "设计" / "designer" / "design"
        2. role containing "frontend" / "前端" / "front-end"
        3. first agent in ``_repo_layout["frontend"]``
        4. None → caller skips supplement
        """
        for cfg in agent_configs:
            role = (cfg.get("role") or "").lower()
            if any(k in role for k in ("ui", "设计", "designer", "design")):
                return cfg.get("agent_id")
        for cfg in agent_configs:
            role = (cfg.get("role") or "").lower()
            if any(k in role for k in ("frontend", "前端", "front-end")):
                return cfg.get("agent_id")
        if self._repo_layout:
            frontend_owners = self._repo_layout.get("frontend", []) or []
            if frontend_owners:
                return frontend_owners[0]
        logger.warning(
            "[v113-F] No UI/frontend agent found — skipping prototype supplement"
        )
        return None

    def _detect_prototype_gap(
        self, project_spec: dict,
    ) -> list[dict]:
        """v113-F: detect req pages mentioned but not in prototypes/.

        Returns list of gap dicts only if prototype coverage < 50% of
        UI-flavored reqs.
        """
        proto_dir = os.path.join(self._shared_dir, "prototypes")
        proto_pages: set[str] = set()
        if os.path.isdir(proto_dir):
            for fname in os.listdir(proto_dir):
                if not fname.endswith(".md"):
                    continue
                try:
                    with open(
                        os.path.join(proto_dir, fname), encoding="utf-8",
                    ) as f:
                        for line in f:
                            if line.startswith("Pages:"):
                                for p in line[len("Pages:"):].split(","):
                                    p = p.strip()
                                    if p:
                                        proto_pages.add(p)
                except Exception:
                    continue

        reqs = project_spec.get("requirements") or []
        ui_reqs: list[dict] = []
        gaps: list[dict] = []
        page_keywords = ("页面", "页", "页签", "弹层", "表单", "列表", "后台")
        for req in reqs:
            content = req.get("content") or req.get("notes") or ""
            if any(k in content for k in page_keywords):
                ui_reqs.append(req)
                if not any(
                    page in content or content[:30] in page
                    for page in proto_pages
                ):
                    gaps.append({
                        "req_id": req.get("id") or "",
                        "page_name": content[:60],
                        "source_req_content": content,
                    })

        if not ui_reqs:
            return []
        coverage = 1.0 - (len(gaps) / len(ui_reqs))
        if coverage >= 0.5:
            logger.info(
                "[v113-F] prototype coverage %.0f%% >= 50%% — "
                "skipping gap filling",
                coverage * 100,
            )
            return []
        logger.info(
            "[v113-F] prototype coverage %.0f%% < 50%% — %d gap(s) to fill",
            coverage * 100, len(gaps),
        )
        return gaps

    def _inject_supplement_subtasks(
        self,
        agent_plans_data: dict,
        gaps: list[dict],
        target_aid: str,
    ) -> None:
        """v113-F: inject supplement subtasks into target agent plan."""
        if not gaps or not target_aid:
            return
        plan = agent_plans_data.setdefault(target_aid, {})
        subtasks = plan.setdefault("subtasks", [])
        for gap in gaps:
            rid = gap.get("req_id", "unknown")
            subtasks.append({
                "id": f"st-prototype-supplement-{rid}",
                "content": (
                    f"为 req {rid} 生成 prototype supplement（按 "
                    f"supplement-template.md 模板）"
                ),
                "files": [f"shared/prototypes/supplement_{rid}.md"],
                "parent_requirements": [rid] if rid != "unknown" else [],
                "parent_prototypes": [gap.get("page_name", "")],
            })
        logger.info(
            "[v113-F] Injected %d supplement subtask(s) into agent %s plan",
            len(gaps), target_aid,
        )

    def _init_repos_from_consensus(self) -> None:
        """Create delivery repos based on consensus project_spec.

        Reads ``/workspace/shared/project_spec.json`` for the ``repos``
        array produced by the roundtable consensus.  Creates one bare
        delivery repo per entry and stores the agent-to-repo mapping
        in ``self._repo_layout``.

        Falls back to a single ``main`` repo if no consensus or no
        ``repos`` key is found.
        """
        spec_path = os.path.join(self._shared_dir, "project_spec.json")
        repos: list[dict] = []
        if os.path.isfile(spec_path):
            try:
                with open(spec_path, encoding="utf-8") as f:
                    spec = json.load(f)
                repos = spec.get("repos", [])
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning(
                    "Failed to read project_spec for repo init: %s", exc,
                )

        if repos and len(repos) > 1:
            # Multi-repo: create one bare repo per consensus entry
            layout: dict[str, list[str]] = {}
            for repo_def in repos:
                name = repo_def.get("name", "")
                if not name:
                    continue
                self.workspace.init_delivery_repo(name)
                agents = repo_def.get("agents", [])
                layout[name] = agents
            self._repo_layout = layout
            logger.info(
                "Multi-repo from consensus: %s",
                {k: v for k, v in layout.items()},
            )
        else:
            # Single repo (simple project or no consensus)
            self.workspace.init_delivery_repo()
            self._repo_layout = None
            logger.info("Single repo mode (no multi-repo consensus)")

        # In sidecar mode, start git daemon so agents can push/pull
        # via git://localhost:9418/ instead of needing repos-vol mount.
        if self._sidecar_mode:
            self.workspace.start_git_daemon()

    def _write_required_flows(self, consensus: dict) -> None:
        """v113-C: write required_flows from consensus to shared/required-flows.json.

        Falls back to copying required-flows-default.json from the bundled
        ux_validation_protocol skill if consensus produced no flows.
        """
        import shutil
        flows_path = os.path.join(self._shared_dir, "required-flows.json")
        flows = (
            consensus.get("required_flows", [])
            if isinstance(consensus, dict) else []
        )
        if flows:
            try:
                with open(flows_path, "w", encoding="utf-8") as f:
                    json.dump(
                        {"version": "v113", "flows": flows},
                        f, ensure_ascii=False, indent=2,
                    )
                logger.info(
                    "[v113-C] required-flows.json written: %d flows",
                    len(flows),
                )
                return
            except Exception as e:
                logger.warning(
                    "[v113-C] write required-flows.json failed: %s", e,
                )

        # Fallback: copy from bundled skill
        src_candidates = [
            "/opt/skills/ux_validation_protocol/required-flows-default.json",
            os.path.join(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                "deploy", "skills", "ux_validation_protocol",
                "required-flows-default.json",
            ),
        ]
        for src in src_candidates:
            if os.path.isfile(src):
                try:
                    shutil.copy(src, flows_path)
                    logger.warning(
                        "[v113-C] consensus no required_flows — "
                        "using default fallback from %s", src,
                    )
                    return
                except Exception as e:
                    logger.warning(
                        "[v113-C] fallback copy failed: %s", e,
                    )
        logger.warning(
            "[v113-C] No required_flows from consensus AND no default "
            "available — skip required-flows.json"
        )

    # ------------------------------------------------------------------
    # Phase B + C: Agent execution with worktree lifecycle
    # ------------------------------------------------------------------

    async def _execute_task_graph(
        self,
        graph_data: dict,
        agent_configs: list[dict],
        llm_config: dict,
    ) -> list[dict]:
        """Execute the TaskGraph with worktree-aware lifecycle.

        1. Start scaffold agent on main branch
        2. Execute scaffold node
        3. Create worktrees for remaining agents
        4. Start remaining agents on their worktrees
        5. Execute remaining nodes in topological order
        """
        from hivecore_core.ones.task_board import TaskItem

        nodes = graph_data.get("nodes", [])
        node_ids = {n.get("node_id", "") for n in nodes}
        dep_map: dict[str, set[str]] = {}
        for node in nodes:
            nid = node.get("node_id", "")
            raw_deps = set(
                graph_data.get("node_dependencies", {}).get(nid, [])
            )
            dep_map[nid] = raw_deps & node_ids

        # Separate scaffold from non-scaffold nodes
        scaffold_node = None
        work_nodes = []
        for node in nodes:
            meta = node.get("metadata", {}) or {}
            if meta.get("is_scaffold"):
                scaffold_node = node
            else:
                work_nodes.append(node)

        # Build agent_id -> config lookup
        config_map = {c["agent_id"]: c for c in agent_configs}

        # --- Phase 1: Populate ProjectTaskBoard from graph_data ---
        _prev_acceptance = self.config.get("_prev_acceptance_per_req", {})
        for node in nodes:
            nid = node.get("node_id", "")
            req_text = node.get("requirement", "")
            if isinstance(req_text, dict):
                req_text = (
                    req_text.get("description")
                    or req_text.get("notes")
                    or str(req_text)
                )
            agent_ids = (
                node.get("assigned_agent_ids")
                or node.get("agent_ids")
                or []
            )
            agent_id = agent_ids[0] if agent_ids else "unassigned"
            meta = node.get("metadata", {}) or {}
            role = meta.get("agent_name", agent_id)

            task_item = TaskItem(
                task_id=nid, description=req_text
            )

            # Annotate with previous round acceptance results
            prev_req_data = _prev_acceptance.get(nid, {})
            if isinstance(prev_req_data, dict) and prev_req_data:
                if prev_req_data.get("passed"):
                    task_item.metadata["prev_acceptance"] = "passed"
                    task_item.metadata["prev_score"] = str(
                        prev_req_data.get("score", "")
                    )
                else:
                    task_item.metadata["prev_acceptance"] = "failed"
                    task_item.metadata["prev_score"] = str(
                        prev_req_data.get("score", "")
                    )
                    task_item.metadata["prev_reason"] = str(
                        prev_req_data.get("reason", "")
                    )[:200]

            self.task_board.assign_task_to_agent(
                task_item, agent_id, role
            )

        # Backfill passed requirements from previous round as completed
        passed_node_ids = self.config.get("_passed_node_ids", [])
        if passed_node_ids:
            original_gd = self.config.get("_original_graph_data", {})
            original_nodes = original_gd.get("nodes", [])
            for orig_node in original_nodes:
                onid = orig_node.get("node_id", "")
                if onid not in passed_node_ids:
                    continue
                orig_req = orig_node.get("requirement", "")
                if isinstance(orig_req, dict):
                    orig_req = (
                        orig_req.get("description")
                        or orig_req.get("notes")
                        or str(orig_req)
                    )
                passed_task = TaskItem(
                    task_id=onid,
                    description=orig_req[:300],
                )
                passed_task.complete("Passed in previous round")
                passed_task.metadata["prev_acceptance"] = "passed"
                self.task_board.add_global_task(passed_task)
            logger.info(
                "Backfilled %d passed requirements into global_tasks",
                len(passed_node_ids),
            )

        # Create shared directory for inter-agent communication
        for subdir in ("contracts", "messages", "references", "prototypes"):
            os.makedirs(
                os.path.join(self._shared_dir, subdir), exist_ok=True
            )

        all_outputs: list[dict] = []
        completed: set[str] = set()
        total = len(nodes)

        # Emit topology snapshot for frontend task graph visualisation
        agent_map = {
            c["agent_id"]: (
                c.get("display_name")
                or self.sse._resolve_name(c.get("role", c["agent_id"]))
            )
            for c in agent_configs
        }
        rn = getattr(self, "_current_round", 1)
        self.sse.on_topology_init(
            graph_data, agent_map,
            round_number=rn, max_rounds=self.max_rounds,
            stage_status={"env-init": "completed", "plan-main": "completed"},
            requirements_data=getattr(self, "_requirements_data", None),
            passed_node_ids=self.config.get("_passed_node_ids", []),
        )

        self.sse.on_progress(
            phase="executing",
            total_tasks=total,
            message=f"Executing {total} task(s)...",
        )

        # --- Phase B.2: Team Consensus + Planning (pre-scaffold) ---
        #
        # P-G.5 方案 C (架构对称): single-agent rounds also go through
        # ``_run_consensus`` so R4 (submit_plan tool loop) is the single
        # producer of ``consensus_plans``. R1/R2/R3 are skipped for
        # single-agent because there is nothing to discuss / synthesize /
        # resolve. The previous gate ``len(work_nodes) > 1`` excluded
        # 1-requirement rounds — those now also pass through so they
        # can populate ``repos[].skills`` via lookup_skills+submit_plan.
        consensus_plans = None
        if work_nodes and not self.config.get(
            "_incremental_round",
        ):
            project_spec, consensus_plans = await self._run_consensus(
                work_nodes, config_map, llm_config,
            )
            # Save original consensus for fix rounds (preserve repo layout)
            if project_spec:
                self.config["_original_consensus"] = project_spec
                # C4: derive file ownership from consensus plans.
                # If a file appears in exactly one agent's plan, that
                # agent is the sole owner and fix rounds must not
                # allow other agents to rewrite it (applies equally
                # to package.json / pyproject.toml / go.mod / any
                # other language's build manifest — rule is
                # language-agnostic).
                _fo_map: dict[str, str] = {}
                _fo_multi: dict[str, list[str]] = {}
                for _aid, _plan in (consensus_plans or {}).items():
                    for _st in _plan.get("subtasks", []):
                        for _f in _st.get("files", []):
                            if _f in _fo_map and _fo_map[_f] != _aid:
                                _fo_multi.setdefault(
                                    _f, [_fo_map[_f]],
                                ).append(_aid)
                                _fo_map.pop(_f, None)
                            elif _f not in _fo_multi:
                                _fo_map[_f] = _aid
                self.config["_file_owners"] = _fo_map
                if _fo_multi:
                    self.config["_file_multi_owners"] = {
                        f: sorted(set(a))
                        for f, a in _fo_multi.items()
                    }
                logger.info(
                    "File ownership locked: %d single-owner, "
                    "%d multi-owner",
                    len(_fo_map), len(_fo_multi),
                )
            if project_spec and scaffold_node:
                _s_aids = (
                    scaffold_node.get("assigned_agent_ids")
                    or scaffold_node.get("agent_ids")
                    or []
                )
                scaffold_aid = _s_aids[0] if _s_aids else "scaffold"
                if scaffold_aid in config_map:
                    config_map[scaffold_aid]["system_prompt"] = (
                        self._enhance_scaffold_prompt_with_spec(
                            config_map[scaffold_aid].get(
                                "system_prompt", "",
                            ),
                            project_spec,
                        )
                    )

        # --- Phase B.2-skills (P-G.5): two-branch processing ---
        # P-G.5 supersedes the P-G.4 single-branch flow. R4 LLM now
        # emits ``repos[].skills[{name, source, reason}]``:
        #
        #   - ``source: catalog`` → existing Phase A flow:
        #     :func:`build_proposal` partitions into auto-install vs
        #     user-must-approve; user-must-approve skills go through
        #     the consent gate (:func:`_wait_for_skill_approval`).
        #   - ``source: create``  → new P-G.5 flow: orchestrator
        #     auto-generates the skill via skillscreator and registers
        #     it; no user approval (the user already triggered the
        #     round, and "create" was R4's judgement of what's needed).
        #
        # Both streams' final skills get installed into agent homes
        # before sidecar startup.
        if self._sidecar_mode and agent_configs:
            from orchestration.composer.skill_proposal_builder import (
                build_proposal,
            )
            from orchestration.composer.skill_creator_trigger import (
                trigger_skill_creation,
            )

            # 1. Split R4 output by source.  ``_split_skill_sources``
            #    walks ``consensus_plans[aid].repos[].skills`` and
            #    returns ``(catalog_by_agent, create_specs)``.
            catalog_by_agent, create_specs = _split_skill_sources(
                consensus_plans or {},
            )
            logger.info(
                "[P-G.5] R4 skill sources: %d agents asked catalog, "
                "%d create specs",
                len(catalog_by_agent), len(create_specs),
            )

            # 2. === create branch (no user approval) ===
            create_result: dict = {'created': [], 'failed': []}
            if create_specs:
                try:
                    import os as _os
                    # Build a sync Anthropic-compatible client for
                    # SkillsCreator. Prefer SKILLS_CREATOR_LLM_* env
                    # overrides when set — staging found GLM-4.7 (the
                    # default AGENT_LLM_MODEL on bigmodel.cn) frequently
                    # mangles tool_use serialization, so we pin to a
                    # known-clean native-tool-use endpoint (e.g.
                    # qwen3.5-plus on dashscope) for skill creation
                    # specifically, without disturbing the rest of the
                    # orchestrator's LLM usage.
                    from orchestration.composer.skill_creator.creator import (
                        SkillsCreator,
                    )
                    from anthropic import Anthropic as _Anthropic

                    _override_api_key = _os.environ.get(
                        "SKILLS_CREATOR_LLM_API_KEY", "",
                    ).strip()
                    _override_base = _os.environ.get(
                        "SKILLS_CREATOR_LLM_BASE_URL", "",
                    ).strip()
                    _override_model = _os.environ.get(
                        "SKILLS_CREATOR_LLM_MODEL", "",
                    ).strip()
                    _override_provider = _os.environ.get(
                        "SKILLS_CREATOR_LLM_PROVIDER", "",
                    ).strip()

                    if _override_api_key and _override_base and _override_model:
                        if _override_provider == "minimax":
                            _creator_client = _Anthropic(
                                auth_token=_override_api_key,
                                base_url=_override_base,
                            )
                        else:
                            _creator_client = _Anthropic(
                                api_key=_override_api_key,
                                base_url=_override_base,
                            )
                        _creator_model = _override_model
                        logger.info(
                            "[skills-creator] using override LLM: "
                            "provider=%s model=%s base=%s",
                            _override_provider or "(unset)",
                            _creator_model, _override_base,
                        )
                    else:
                        from orchestration._coupling_estimator import (
                            _llm_client_and_model,
                        )
                        _creator_client, _creator_model = (
                            _llm_client_and_model()
                        )
                    skills_creator = SkillsCreator(
                        client=_creator_client, model=_creator_model,
                    )
                    create_result = await trigger_skill_creation(
                        api_client=self.api_client,
                        specs=create_specs,
                        creator=skills_creator,
                        eval_tools={},
                    )
                    logger.info(
                        "[P-G.5] create result: %d created, %d failed",
                        len(create_result['created']),
                        len(create_result['failed']),
                    )
                    # P-G.5 Stage 3: enqueue official skill-creator pipeline
                    # for each created skill (fire-and-forget HTTP POST).
                    await _fire_eval_and_preview_for_created_skills(
                        api_client=self.api_client,
                        create_result=create_result,
                        round_id=str(getattr(self, 'execution_round_id', '') or ''),
                        reason='R4 auto-create',
                    )
                    # Phase B: surface SEMANTIC_DUPLICATE rejections so
                    # the R4 LLM can adjust the plan in the next
                    # iteration (use catalog hit or rename the spec).
                    semantic_dups = [
                        f for f in create_result.get('failed', [])
                        if f.get('reason') == 'SEMANTIC_DUPLICATE'
                    ]
                    if semantic_dups:
                        logger.info(
                            "[P-G.5] R4 SEMANTIC_DUPLICATE x%d: %s",
                            len(semantic_dups),
                            ", ".join(
                                f"{d['name']}->"
                                f"{(d.get('similar_to') or {}).get('name')}"
                                for d in semantic_dups
                            ),
                        )
                except Exception:
                    logger.exception(
                        "[P-G.5] trigger_skill_creation crashed; "
                        "degrading: skip create branch, keep round running",
                    )
                    create_result = {'created': [], 'failed': []}

            newly_created_names = [
                c['name'] for c in create_result['created']
            ]

            # 3. === catalog branch (existing Phase A flow) ===
            # Phase A.1 hotfix (2026-05-15) reminder: project_id must be
            # an int — ``build_proposal`` does its lookups via HTTP, not
            # ORM, but the API expects an integer PK.
            try:
                _project_pk = (
                    int(self.project_id) if self.project_id else None
                )
            except (TypeError, ValueError):
                logger.warning(
                    "[P-G.5] project_id=%r is not a valid int; "
                    "skipping grant lookup",
                    self.project_id,
                )
                _project_pk = None

            try:
                partitioned = build_proposal(
                    api_client=self.api_client,
                    project_id=_project_pk,
                    suggested_by_agent=catalog_by_agent,
                )
            except Exception:
                logger.exception(
                    "[P-G.5] build_proposal failed; degrading: install "
                    "nothing dynamic but keep the round running",
                )
                partitioned = {
                    'auto_install': [],
                    'to_propose': [],
                    'unknown': sorted({
                        n for names in catalog_by_agent.values()
                        for n in names
                    }),
                }

            if partitioned['unknown']:
                logger.warning(
                    "[P-G.5] catalog branch had unknown skill names: %s",
                    partitioned['unknown'],
                )

            # 4. Pause-gate (Phase A): wait for user approval if any
            #    catalog proposals exist.  Forward auto_created_skills
            #    so the UI can display what was minted in this round.
            import asyncio as _asyncio

            decision = await _asyncio.to_thread(
                _wait_for_skill_approval,
                api_client=self.api_client,
                round_id=self.execution_round_id,
                round_seq=self._round_seq,
                proposed_skills=partitioned['to_propose'],
                auto_install=(
                    list(partitioned['auto_install'])
                    + list(newly_created_names)
                ),
                auto_created_skills=[
                    {
                        'name': c['name'],
                        'requested_by_agents': c.get(
                            'requested_by_agents', [],
                        ),
                    }
                    for c in create_result['created']
                ],
                poll_interval_sec=10.0,
                timeout_sec=24 * 3600,
            )
            self._approved_skills = decision['final_skills']
            self._rejected_skills_for_round = decision['rejected_skills']
            self._created_skills_for_round = list(newly_created_names)
            self._failed_create_skills_for_round = list(
                create_result['failed']
            )
            # Roadmap §3.3 G3 adoption-hook: assemble per-agent mapping.
            # ``catalog_by_agent`` already has {agent_id: [catalog_skill_name, ...]};
            # auto-created skills are appended to each agent that requested them
            # (the create spec's ``requested_by_agents`` list).
            agent_skill_assignments: dict[str, list[str]] = {
                aid: list(names) for aid, names in catalog_by_agent.items()
            }
            for spec in create_specs:
                spec_name = spec.get('name')
                if not spec_name or spec_name not in newly_created_names:
                    continue
                for aid in (spec.get('requested_by_agents') or []):
                    agent_skill_assignments.setdefault(aid, []).append(spec_name)
            # dedup per agent
            self._round_skill_assignments = {
                aid: sorted(set(names))
                for aid, names in agent_skill_assignments.items()
            }
            logger.info(
                "[P-G.5] decision: via=%s final=%s rejected=%s "
                "created=%s failed_create=%s",
                decision['decided_via'],
                decision['final_skills'],
                decision['rejected_skills'],
                newly_created_names,
                [f['name'] for f in create_result['failed']],
            )

            # 5. Install (all approved + all created) to each agent's
            #    home.  ``self._approved_skills`` already contains the
            #    union of catalog-approved + newly-created (the gate
            #    added them via ``auto_install``).
            if self._approved_skills:
                from orchestration.agent_home_preparer import (
                    prepare_agent_home,
                )

                for _cfg in agent_configs:
                    _aid = _cfg.get("agent_id")
                    if not _aid:
                        continue
                    try:
                        _report = prepare_agent_home(
                            agent_id=_aid,
                            home_root=self._agent_home_dir(_aid),
                            baked_paths=[],  # skip re-baking; dynamic only
                            dynamic_skills=list(self._approved_skills),
                        )
                        self._skill_install_reports[_aid] = (
                            _merge_skill_install_reports(
                                self._skill_install_reports.get(_aid),
                                _report,
                            )
                        )
                        logger.info(
                            "[P-G.5] %s: installed approved skills %s",
                            _aid, self._approved_skills,
                        )
                    except Exception:
                        logger.exception(
                            "[%s] P-G.5 dynamic prepare_agent_home failed; "
                            "continuing without approved skills",
                            _aid,
                        )

                # T7': write per-agent skill_invocation_meta.json so the Stop hook
                # can authenticate its callback POST to /api/v1/skill-invocations/.
                # Token are pre-minted on the Celery host (the ECI container has
                # no Django and cannot sign with ``SECRET_KEY``); we just read
                # them out of the orchestrator config and write the per-agent
                # file. Skipped silently per-agent on failure — the hook is a
                # tracking nicety, not on the round-success critical path.
                try:
                    from orchestration.composer.skill_invocation_meta import (
                        write_skill_invocation_meta,
                    )
                    _sit_tokens = self.config.get(
                        "skill_invocation_tokens"
                    ) or {}
                    _backend_url = (
                        self.config.get("skill_invocation_url")
                        or self.config.get("backend_api_url")
                        or os.environ.get("BACKEND_API_URL")
                        or "https://mainapi.yisuitec.com"
                    )
                    # ``skill_invocation_url`` carries the full path already;
                    # ``backend_api_url`` / env carries only the base — strip
                    # the path suffix so ``write_skill_invocation_meta`` can
                    # re-append it uniformly via ``rstrip("/") + PATH``.
                    if _backend_url.endswith("/api/v1/skill-invocations/"):
                        _backend_url = _backend_url[
                            : -len("/api/v1/skill-invocations/")
                        ]
                    for _cfg in agent_configs:
                        _aid = _cfg.get("agent_id")
                        if not _aid:
                            continue
                        _token = _sit_tokens.get(_aid)
                        if not _token:
                            logger.warning(
                                "[%s] no pre-minted skill_invocation token "
                                "in config; Stop hook callbacks disabled "
                                "for this agent",
                                _aid,
                            )
                            continue
                        try:
                            write_skill_invocation_meta(
                                home_root=self._agent_home_dir(_aid),
                                project_id=str(self.project_id or ""),
                                round_seq=int(self._round_seq or 0),
                                agent_id=_aid,
                                skill_names=list(self._approved_skills),
                                backend_url=_backend_url,
                                token=_token,
                            )
                        except Exception:
                            logger.exception(
                                "[%s] skill_invocation_meta write failed; "
                                "Stop hook callbacks will be no-ops for this agent",
                                _aid,
                            )
                except Exception:
                    logger.exception(
                        "[skill-invocation-meta] setup failed; "
                        "Stop hook callbacks disabled for this round"
                    )

        # --- Init delivery repos from consensus (after consensus writes
        # project_spec.json, before scaffold/agents need the repos) ---
        if self._use_delivery_repo:
            self._init_repos_from_consensus()

        # v113-C: write required-flows.json from consensus project_spec
        # (or fallback to ux_validation_protocol default). UX acceptance
        # skill reads this file to drive browser_ flow validation.
        # project_spec 只在多 work_nodes 分支定义；fallback 读文件。
        try:
            _spec_for_flows: dict = {}
            try:
                _spec_for_flows = project_spec or {}  # noqa: F821
            except NameError:
                _spec_path = os.path.join(
                    self._shared_dir, "project_spec.json",
                )
                if os.path.isfile(_spec_path):
                    try:
                        with open(_spec_path, encoding="utf-8") as _sf:
                            _spec_for_flows = json.load(_sf) or {}
                    except (json.JSONDecodeError, OSError):
                        _spec_for_flows = {}
            self._write_required_flows(_spec_for_flows)
        except Exception as e:
            logger.warning(
                "[v113-C] write_required_flows failed: %s — continuing",
                e,
            )

        # --- Scaffold phase (on main branch) ---
        # In incremental retry mode, scaffold already ran in a previous
        # round — skip it.  We detect this by checking if repo has more
        # than the initial empty commit.
        skip_scaffold = False
        if scaffold_node and self.config.get("_incremental_round"):
            try:
                ret = self.workspace._run_git(
                    "rev-list", "--count", "HEAD", check=False,
                )
                commit_count = int(ret.stdout.strip() or "0")
                if commit_count > 1:
                    skip_scaffold = True
                    nid = scaffold_node["node_id"]
                    completed.add(nid)
                    self.sse.on_topology_update(nid, "completed")
                    all_outputs.append({
                        "node_id": nid,
                        "agent_role": "scaffold",
                        "success": True,
                        "output_text": "(reused from previous round)",
                        "artifacts": [],
                        "usage": {},
                        "error": "",
                    })
                    logger.info(
                        "Incremental round: skipping scaffold (already committed)"
                    )
            except Exception:
                pass  # Fall through to normal scaffold execution

        # --- Incremental round: team consensus on fix strategy ---
        # P-G.5 方案 C: drop the ``> 1`` gate so fix rounds with a
        # single work_node still flow through R4 (skills are still
        # subject to per-round consent in B.2-skills).
        if self.config.get("_incremental_round") and work_nodes:
            _, consensus_plans = await self._run_consensus(
                work_nodes, config_map, llm_config,
                acceptance_feedback=self.config.get("acceptance_feedback"),
            )

        if scaffold_node and not skip_scaffold:
            nid = scaffold_node["node_id"]
            agent_ids = (
                scaffold_node.get("assigned_agent_ids")
                or scaffold_node.get("agent_ids")
                or []
            )
            agent_id = agent_ids[0] if agent_ids else "scaffold"
            cfg = config_map.get(agent_id, {})

            self.sse.on_topology_update(
                nid, "running",
                started_at=datetime.now(timezone.utc).isoformat(),
            )

            # Start scaffold agent
            if self._use_delivery_repo:
                # v112: scaffold clone 只带 owner repos，避免污染主 agent reuse
                scaffold_repos = None
                if self._repo_layout:
                    _role = cfg.get("role")
                    scaffold_repos = [
                        name for name, roles in self._repo_layout.items()
                        if _role in roles or agent_id in roles or not roles
                    ] or None
                scaffold_dir = self.workspace.create_agent_clone(
                    agent_id, cfg.get("role", "scaffold"),
                    repos=scaffold_repos,
                )
            else:
                scaffold_dir = self.workspace.repo_dir
            instance = await self.launcher.start_agent(
                agent_id=agent_id,
                role=cfg.get("role", "scaffold"),
                system_prompt=cfg.get("system_prompt", ""),
                workspace_dir=scaffold_dir,
                **{k: v for k, v in llm_config.items()
                   if k not in ("agent_id", "role", "system_prompt",
                                "workspace_dir")},
            )
            ready = await self.launcher.wait_for_agents([instance])

            if not ready:
                all_outputs.append({
                    "node_id": nid,
                    "agent_role": "scaffold",
                    "success": False,
                    "output_text": "",
                    "artifacts": [],
                    "usage": {},
                    "error": "Scaffold agent failed to start",
                })
                return all_outputs

            self._agent_instances[agent_id] = instance

            context = self._build_context(scaffold_node, self.requirement, [])
            context = (
                "开始前先执行 /scaffold 创建项目基础结构，"
                "然后执行 /deliver 提交推送。\n\n"
                + context
            )
            output = await self.executor.execute_node(
                nid, instance.url, instance.role, context
            )

            # Task-level validation: check for errors and retry once
            output = await self._validate_and_retry(
                output, nid, instance, scaffold_node,
            )
            all_outputs.append(output)
            self._accumulate_usage(output.get("usage", {}))

            if output["success"]:
                completed.add(nid)
                self.sse.on_topology_update(nid, "completed")
                if nid in self.task_board.global_tasks:
                    self.task_board.global_tasks[nid].complete(
                        output.get("output_text", "")[:200]
                    )
            else:
                self.sse.on_topology_update(nid, "failed")
                if nid in self.task_board.global_tasks:
                    self.task_board.global_tasks[nid].fail(
                        output.get("error", "")[:200]
                    )

            # Stop scaffold agent (done with it).
            # Scaffold always runs via ProcessLauncher even in sidecar
            # mode (it runs before agent containers are utilized).
            if not self._sidecar_mode:
                await self.launcher.stop_agent(instance)

            # Repo layout is now set from consensus in
            # _init_repos_from_consensus(), no longer from scaffold.
            # Keep scaffold output for backward compat logging.
            if self._use_delivery_repo and output.get("success"):
                logger.info(
                    "Scaffold completed. Repo layout from consensus: %s",
                    self._repo_layout,
                )

        # --- Create worktrees and start work agents ---
        work_agent_ids = set()
        for node in work_nodes:
            aids = (
                node.get("assigned_agent_ids")
                or node.get("agent_ids")
                or []
            )
            work_agent_ids.update(aids)

        # Pre-compute agent roles and ports for team_peers injection.
        # In sidecar mode, ports come from _sidecar_map; otherwise ports
        # are allocated sequentially by ProcessLauncher.
        agent_port_map: dict[str, dict] = {}
        if self._sidecar_mode:
            for aid in sorted(work_agent_ids):
                sidecar_info = self._sidecar_map.get(aid, {})
                port = int(sidecar_info.get("port", 0))
                cfg = config_map.get(aid, {})
                agent_port_map[aid] = {
                    "url": f"http://127.0.0.1:{port}",
                    "role": cfg.get("role", aid),
                }
            # MCP Agent port from sidecar map if present, else leave absent
            mcp_sidecar = self._sidecar_map.get("mcp-agent", {})
            if mcp_sidecar:
                agent_port_map["mcp-agent"] = {
                    "url": f"http://127.0.0.1:{mcp_sidecar['port']}",
                    "role": "mcp-manager",
                }
        else:
            current_port = self.launcher._next_port
            for aid in sorted(work_agent_ids):
                cfg = config_map.get(aid, {})
                agent_port_map[aid] = {
                    "url": f"http://127.0.0.1:{current_port}",
                    "role": cfg.get("role", aid),
                }
                current_port += 1

            # P-G.5 cleanup: previously pre-allocated a port for the
            # dedicated MCP Agent (``mcp-agent``) and seeded TEAM_PEERS
            # with it. That agent has been retired (``_start_mcp_agent``
            # removed) — leaving the stale peer entry behind would make
            # ``ask_peer("mcp-agent", ...)`` hang on a closed socket.

        agent_instances: list = []
        for aid in work_agent_ids:
            cfg = config_map.get(aid, {})
            role = cfg.get("role", aid)

            if self._use_delivery_repo:
                # Determine which repos this agent should access
                if self._repo_layout:
                    repos_for_agent = [
                        name for name, roles
                        in self._repo_layout.items()
                        if role in roles or aid in roles or not roles
                    ]
                    if not repos_for_agent:
                        # No match — clone all repos as safety net
                        logger.warning(
                            "Agent %s (role=%s) matched no repo in "
                            "layout %s — cloning all repos",
                            aid, role, self._repo_layout,
                        )
                        repos_for_agent = list(
                            self._repo_layout.keys()
                        )
                else:
                    repos_for_agent = None  # single repo — clone all
                agent_template = cfg.get("template", "")
                work_dir = self.workspace.create_agent_clone(
                    aid, role, repos=repos_for_agent,
                    template=agent_template,
                )
            else:
                work_dir = self.workspace.create_worktree(aid)

            # Build team_peers excluding self
            peers = {
                k: v for k, v in agent_port_map.items() if k != aid
            }
            team_peers_json = json.dumps(peers, ensure_ascii=False)

            # Build per-agent MCP config (base + peer-comm server)
            cfg.setdefault("agent_id", aid)
            agent_mcp_json = self._build_agent_mcp_config(
                cfg, peers,
            )

            # Build enriched system prompt with identity context
            base_prompt = cfg.get("system_prompt", "")
            identity_prompt = self._build_identity_prompt(
                aid, role, cfg, peers,
            )
            full_prompt = (
                f"{identity_prompt}\n\n{base_prompt}"
                if identity_prompt else base_prompt
            )

            if not self._sidecar_mode:
                inst = await self.launcher.start_agent(
                    agent_id=aid,
                    role=role,
                    system_prompt=full_prompt,
                    workspace_dir=work_dir,
                    team_peers=team_peers_json,
                    mcp_config=agent_mcp_json,
                    **{k: v for k, v in llm_config.items()
                       if k not in ("agent_id", "role", "system_prompt",
                                    "workspace_dir", "team_peers",
                                    "mcp_config")},
                )
                agent_instances.append(inst)
            else:
                # Sidecar mode: write TEAM_PEERS to the agent's home
                # volume so the pre-started container's peer_comm
                # MCP server can discover its peers via
                # ``~/.claude/team_peers.json``.
                #
                # P-G.5 hotfix: previously we ALSO wrote ``agent_mcp_json``
                # into ``~/.claude/settings.json`` here. That was wrong on
                # two counts: (a) Claude Code's ``settings.json`` schema is
                # ``{"hooks": ..., "permissions": ..., "model": ..., ...}``,
                # not ``{"mcpServers": ...}`` — feeding the latter caused
                # the CLI to bail out with exit code 1 on its next launch,
                # taking out the round; (b) the sidecar reads its MCP
                # config from the ``AGENT_MCP_CONFIG`` env var (or from
                # container-level ``MCP_CONFIG``), so writing here had no
                # downstream consumer anyway. Keep the per-agent peer-comm
                # registration via the existing env-var path; drop the
                # settings.json write entirely.
                agent_home = self._agent_home_dir(aid)
                os.makedirs(agent_home, exist_ok=True)

                # Write TEAM_PEERS file
                peers_path = os.path.join(agent_home, "team_peers.json")
                try:
                    with open(peers_path, "w") as f:
                        json.dump(peers, f, ensure_ascii=False)
                    logger.debug(
                        "Wrote team_peers.json for agent %s → %s",
                        aid, peers_path,
                    )
                except OSError as exc:
                    logger.warning(
                        "Failed to write team_peers.json for agent %s "
                        "at %s: %s — peer-comm will fall back to env var",
                        aid, peers_path, exc,
                    )

        if self._sidecar_mode:
            ready_agents = await self._start_sidecar_agents(
                work_agent_ids, config_map, llm_config,
            )
        else:
            ready_agents = await self.launcher.wait_for_agents(agent_instances)
            for inst in ready_agents:
                self._agent_instances[inst.agent_id] = inst

        if not ready_agents and work_nodes:
            logger.error("No work agents became ready")

        # P-G.5 cleanup: previously dispatched ``_start_mcp_agent`` here.
        # In sidecar mode that function was a documented no-op (the ECI
        # multi-container launcher cannot append a 4th container at
        # runtime) and returned ``None`` unconditionally; in process
        # mode the dedicated MCP Agent was never depended on by the
        # round (work agents fall through to container-level MCPs). The
        # call site only produced log noise — removed.

        # --- Phase B.5: Planning (from consensus or standalone) ---
        enable_planning = self.config.get("enable_planning", True)
        agent_plans: dict | None = None

        if consensus_plans:
            # Convert raw consensus plans to AgentTaskBoard
            from hivecore_core.ones.task_board import AgentTaskBoard, TaskItem
            agent_plans = {}
            for _ap_aid, _ap_data in consensus_plans.items():
                _ap_cfg = config_map.get(_ap_aid, {})
                _ap_board = AgentTaskBoard(
                    agent_id=_ap_aid,
                    agent_name=_ap_cfg.get("role", _ap_aid),
                    role=_ap_cfg.get("role", "developer"),
                )
                for _st in _ap_data.get("subtasks", []):
                    _st_desc = _st.get("description", "")
                    # Inject contract warnings from R4.5b
                    _cw = _st.get("_contract_warnings", [])
                    if _cw:
                        _st_desc += (
                            "\n\n## 接口约束\n"
                            + "\n".join(f"- {w}" for w in _cw)
                        )
                    # Inject shared area guidance
                    _st_desc += (
                        "\n\n## 开始前必读\n"
                        "- 端口和地址配置: "
                        "`/workspace/shared/services.json`"
                        "（**不要自行选择端口**）\n"
                        "- API 契约: "
                        "`/workspace/shared/contracts/`"
                    )
                    def _str_join(lst: object) -> str:
                        if not isinstance(lst, list):
                            return ""
                        parts: list[str] = []
                        for item in lst:
                            if isinstance(item, str):
                                parts.append(item)
                            elif isinstance(item, dict):
                                # Agent may emit {"id": "X"} or {"task_id": "X"}
                                v = (
                                    item.get("id")
                                    or item.get("task_id")
                                    or item.get("name")
                                    or ""
                                )
                                if v:
                                    parts.append(str(v))
                            else:
                                parts.append(str(item))
                        return ",".join(parts)
                    _ap_task = TaskItem(
                        task_id=_st.get("id", f"sub-{_ap_aid}"),
                        description=_st_desc,
                        metadata={
                            "files": _str_join(_st.get("files", [])),
                            "depends_on": _str_join(
                                _st.get("depends_on", []),
                            ),
                            "parent_requirements": _str_join(
                                _st.get("parent_requirements", []),
                            ),
                        },
                    )
                    _ap_board.add_task(_ap_task)
                _deps = _ap_data.get("dependencies_on_others", [])
                # Sanitize: keep only dict entries
                _deps = [
                    d for d in _deps
                    if isinstance(d, dict)
                ]
                # Store coarse cross-agent deps (Round 4)
                if _deps:
                    _ap_board.tasks.setdefault("_meta", TaskItem(
                        task_id="_meta",
                        description="Agent dependencies metadata",
                    ))
                    _ap_board.tasks["_meta"].metadata["cross_deps"] = (
                        json.dumps(_deps, ensure_ascii=False)
                    )
                # Store fine-grained deps (Round 5) if present
                _fine = _ap_data.get("_fine_deps", [])
                if _fine:
                    _ap_board.tasks.setdefault("_meta", TaskItem(
                        task_id="_meta",
                        description="Agent dependencies metadata",
                    ))
                    _ap_board.tasks["_meta"].metadata["fine_deps"] = (
                        json.dumps(_fine, ensure_ascii=False)
                    )
                agent_plans[_ap_aid] = _ap_board
            logger.info(
                "Using consensus plans: %d agent(s)", len(agent_plans),
            )

        elif enable_planning and ready_agents and work_nodes:
            # Fallback: standalone planning + AA review
            self.sse.on_progress(
                phase="planning",
                message="Agents creating execution plans...",
            )
            agent_plans = await self._run_planning_phase(
                work_nodes, config_map, llm_config,
            )
            if agent_plans:
                approved, review_feedback = await self._run_aa_review(
                    agent_plans, llm_config,
                )
                if not approved and review_feedback:
                    logger.info("AA review requested adjustments, re-planning")
                    revised = await self._run_planning_phase(
                        work_nodes, config_map, llm_config,
                        review_feedback=review_feedback,
                    )
                    if revised:
                        agent_plans = revised

        if agent_plans:
            # Merge confirmed plans into TaskBoard
            for agent_id, board in agent_plans.items():
                self.task_board.agent_boards[agent_id] = board

            # Expand graph: replace requirement nodes with subtask nodes
            expanded_graph, expanded_work = (
                self._expand_graph_with_subtasks(
                    graph_data, work_nodes, agent_plans, config_map,
                )
            )
            # Update graph_data and work_nodes for execution
            graph_data = expanded_graph
            work_nodes = expanded_work
            # Rebuild dep_map from expanded graph
            expanded_node_ids = {
                n.get("node_id", "") for n in graph_data["nodes"]
            }
            dep_map = {}
            for n in graph_data["nodes"]:
                nid = n.get("node_id", "")
                raw = set(
                    graph_data["node_dependencies"].get(nid, [])
                )
                dep_map[nid] = raw & expanded_node_ids

            # Re-emit topology with expanded graph, preserving
            # already-completed nodes (e.g. scaffold)
            self.sse.on_topology_init(
                graph_data, agent_map, completed_nodes=completed,
                round_number=rn, max_rounds=self.max_rounds,
                stage_status={"env-init": "completed", "plan-main": "completed"},
                requirements_data=getattr(self, "_requirements_data", None),
                passed_node_ids=self.config.get("_passed_node_ids", []),
            )

            self.sse.on_progress(
                phase="planning",
                message=(
                    f"Planning complete: {len(agent_plans)} agent(s), "
                    f"{len(expanded_work)} subtask(s) to execute"
                ),
            )

        # --- Push tasks to agent task boards ---
        # Group work nodes by assigned agent.  Tasks with unmet cross-agent
        # dependencies start as "blocked"; the orchestrator will PATCH them
        # to "pending" once their deps complete.

        # Step 1: Build full node→agent mapping FIRST so cross-agent
        # dependency detection works regardless of iteration order.
        node_agent: dict[str, str] = {}   # node_id -> agent_id
        for node in work_nodes:
            nid = node.get("node_id", "")
            aids = (
                node.get("assigned_agent_ids")
                or node.get("agent_ids")
                or []
            )
            if aids:
                node_agent[nid] = aids[0]

        # Step 2: Build task dicts with correct blocked/pending status.
        agent_tasks_map: dict[str, list[dict]] = {}
        # v131: collect for batched concurrent plan-critique
        _pending_critique: list[tuple[str, dict]] = []
        for node in work_nodes:
            nid = node.get("node_id", "")
            agent_id = node_agent.get(nid, "")
            if not agent_id:
                continue

            # Determine initial status: if all deps are completed or belong
            # to the same agent (same board will order them), start as pending.
            # If any dep is from a different agent and not yet completed, block.
            deps = dep_map.get(nid, set())
            cross_agent_deps = {
                d for d in deps
                if d not in completed
                and node_agent.get(d) and node_agent[d] != agent_id
            }
            initial_status = "blocked" if cross_agent_deps else "pending"

            req_text = node.get("requirement", "")
            if isinstance(req_text, dict):
                req_text = (
                    req_text.get("description")
                    or req_text.get("notes")
                    or str(req_text)
                )
            meta = node.get("metadata", {}) or {}
            task_dict = {
                "task_id": nid,
                "description": req_text,
                "status": initial_status,
                "parent_task_id": meta.get("parent_requirement_id"),
                "metadata": {
                    k: str(v) for k, v in meta.items()
                    if k in (
                        "is_subtask", "parent_requirement_id",
                        "agent_name", "is_scaffold",
                    )
                },
            }
            # v131: defer plan-critique to batched concurrent run
            _pending_critique.append((agent_id, task_dict))

            agent_tasks_map.setdefault(agent_id, []).append(task_dict)
            # v115-2a: cache for redispatch on retry
            self._task_dispatch_cache[(agent_id, nid)] = task_dict

        # v131: batch concurrent plan-critique. R1 path no-ops inside
        # the helper (`_should_run_plan_critique` returns False when
        # `_incremental_round` is unset), so the only real workload here
        # is when this code path is taken for fix rounds.
        if _pending_critique:
            logger.info(
                "[v131] task-graph plan-critique batch: %d subtask(s) "
                "(no-op on R1)",
                len(_pending_critique),
            )
            _pc_t0 = time.monotonic()
            await self._apply_plan_critique_batch(
                _pending_critique, max_concurrent=4,
            )
            logger.info(
                "[v131] task-graph plan-critique batch done in %.1fs",
                time.monotonic() - _pc_t0,
            )

        # Inject skill invocations into task lists:
        # - First task: prepend /setup skill call
        # - Append verify+deliver task at the end
        for aid, task_list in agent_tasks_map.items():
            if not task_list:
                continue
            # Prepend /setup to first task
            first = task_list[0]
            first["description"] = (
                "开始前先执行 /setup 读取团队契约和项目规范，"
                "然后再开始以下任务：\n\n"
                + first["description"]
            )
            # Append verify+deliver as final task — inline key steps
            # so the agent executes them directly without relying on
            # skill invocation.
            task_list.append({
                "task_id": f"{aid}/task-verify-deliver",
                "description": (
                    "所有编码任务完成后，执行以下验证和交付步骤：\n\n"
                    "## Step 1: 写 startup manifest\n\n"
                    "在你的**仓库根目录**写 `startup_manifest.json`，"
                    "每个 service 必须声明 type / slug / label / port。\n"
                    '```json\n'
                    '{\n'
                    '  "services": [{\n'
                    '    "name": "服务名（唯一）",\n'
                    '    "type": "frontend 或 backend",\n'
                    '    "slug": "user / admin / merchant / api",\n'
                    '    "label": "中文显示名（如 用户端 / 管理后台）",\n'
                    '    "is_primary": true,   // 仅 frontend；一项目一个\n'
                    '    "cwd": ".",\n'
                    '    "install": "安装命令",\n'
                    '    "build": "构建命令（可选）",\n'
                    '    "start": "启动命令（必须绑定 0.0.0.0）",\n'
                    '    "port": 端口号,\n'
                    '    "health": "健康检查路径",\n'
                    '    "credentials": [\n'
                    '      {"role": "管理员", "username": "admin",\n'
                    '       "password": "admin123",\n'
                    '       "login_url": "/admin/login"}\n'
                    '    ]\n'
                    '  }]\n'
                    '}\n'
                    '```\n'
                    "规则：`start` 用 `npx/node/python -m`，禁止裸命令；"
                    "必须绑定 `0.0.0.0`；`health` 必须返回 2xx。\n"
                    "多前端项目（用户端+管理后台）请每个前端一个 service，"
                    "slug 不同，只有一个 `is_primary: true`。\n"
                    "如果某服务需要登录，在 `credentials` 中列出测试账号。\n\n"
                    "## Step 2: 安装依赖并构建\n\n"
                    "执行 manifest 中的 install 和 build 命令。\n\n"
                    "## Step 3: 启动服务并验证\n\n"
                    "```bash\n"
                    "fuser -k {port}/tcp 2>/dev/null || true\n"
                    "sleep 1\n"
                    "stdbuf -oL -eL nohup {start_cmd} > /tmp/svc-test.log 2>&1 &\n"
                    "sleep 3\n"
                    "curl -sf http://localhost:{port}{health}\n"
                    "```\n"
                    "健康检查失败则查看 `/tmp/svc-test.log`，修复后重试（最多 3 次）。\n"
                    "**验证通过后保持服务运行，不要杀掉进程。**\n\n"
                    "## Step 3.5: 端点完整性检查\n\n"
                    "读取 `/workspace/shared/contracts/api_spec.json`（如存在），"
                    "对你实现的每个端点跑 curl。**2xx/4xx 都算 OK，"
                    "404/connection refused 必须修复再交付**。"
                    "前端则 `curl http://localhost:{port}/` 验证 HTML 返回"
                    "含预期关键词（如项目标题、主组件 class）。\n\n"
                    "## Step 4: 提交并推送代码\n\n"
                    "```bash\n"
                    "git add -A && git commit -m 'feat: 完成开发'\n"
                    "git pull --no-rebase origin main\n"
                    "git push origin main\n"
                    "```\n"
                    "push 失败则 pull 后重试，最多 3 次。\n\n"
                    "⚠️ 重要：验证命令失败时，必须先修改代码再重试。"
                    "连续两次仍失败则跳过并标注原因。"
                ),
                "status": "pending",
            })

        # Push to all agents
        push_coros = []
        for aid, task_list in agent_tasks_map.items():
            inst = self._agent_instances.get(aid)
            if inst:
                push_coros.append(
                    self.executor.push_tasks_to_agent(inst.url, task_list)
                )
        if push_coros:
            await asyncio.gather(*push_coros, return_exceptions=True)
            logger.info(
                "Pushed tasks to %d agent board(s)", len(push_coros),
            )

        # --- Build cross-agent dependency index ---
        # For each node, which nodes in OTHER agents are blocking it?
        # When a node completes, look up who to unblock.
        #   dependents_map[completed_nid] = [(blocked_nid, blocked_agent_id)]
        #
        # All keys and dep entries are stored lowercase.  LLMs often
        # emit fine-dep target ids in a different casing from the
        # spawn-time agent id (Agent-335-3-dd324a vs agent-335-3-dd324a);
        # without normalisation, dependents_map.get(board_task_id)
        # silently misses and the waiter is never unblocked.  We also
        # register each completion (board_task_id) in lowercase on the
        # callback side.
        def _ckey(s: str) -> str:
            return (s or "").lower()

        dependents_map: dict[str, list[tuple[str, str]]] = {}
        remaining_nodes = {n["node_id"]: n for n in work_nodes}
        for nid, agent_id in node_agent.items():
            for dep_nid in dep_map.get(nid, set()):
                dep_agent = node_agent.get(dep_nid, "")
                if dep_agent and dep_agent != agent_id:
                    dependents_map.setdefault(_ckey(dep_nid), []).append(
                        (nid, agent_id)
                    )

        # Track which tasks are still blocked by cross-agent deps.
        # Key: blocked_nid (lowercase), Value: set of dep nids
        # (lowercase) from other agents not yet completed.
        cross_blocks: dict[str, set[str]] = {}
        for nid, agent_id in node_agent.items():
            deps = dep_map.get(nid, set())
            x_deps = {
                _ckey(d) for d in deps
                if d not in completed
                and node_agent.get(d, agent_id) != agent_id
            }
            if x_deps:
                cross_blocks[_ckey(nid)] = x_deps

        # --- Callbacks for board-mode per-task completion ---

        # Track which agents have emitted their terminal verify-deliver.
        # Once all have, we cancel any remaining blocked tasks so agent
        # board loops can exit cleanly — without this, one stale blocked
        # task leaves its board loop waiting forever and the
        # asyncio.gather below never returns.
        _verify_delivered: set[str] = set()

        async def _on_board_task_complete(
            board_task_id: str, data: dict,
        ) -> None:
            """Called when an agent completes a board task."""
            completed.add(board_task_id)
            self.sse.on_topology_update(board_task_id, "completed")
            if board_task_id in self.task_board.global_tasks:
                self.task_board.global_tasks[board_task_id].complete(
                    str(data.get("output", ""))[:200]
                )
            self._accumulate_usage(data.get("usage", {}))
            self._check_requirement_completion(board_task_id, completed)

            # If this is the terminal verify-deliver for an agent,
            # remember it.  When every agent has reached that point, we
            # cancel all remaining blocked tasks to let their board
            # loops exit.
            if board_task_id.endswith("/task-verify-deliver"):
                aid_prefix = board_task_id.split("/task-verify-deliver")[0]
                _verify_delivered.add(aid_prefix)
                # Match case-insensitively: LLM sometimes shortens or
                # lowercases agent ids in fine-deps and in board task
                # ids, so the aid_prefix can drift from the expected
                # spawn-time id.
                _lower_delivered = {
                    x.lower() for x in _verify_delivered
                }
                expected_lower = {
                    b.lower() for b in board_agents
                }
                if (
                    expected_lower
                    and expected_lower.issubset(_lower_delivered)
                ):
                    logger.info(
                        "All %d agents emitted verify-deliver; "
                        "cancelling remaining blocked tasks",
                        len(expected_lower),
                    )
                    for _aid, _inst in list(
                        self._agent_instances.items(),
                    ):
                        if not _inst:
                            continue
                        try:
                            _board = (
                                await self.executor.get_agent_taskboard(
                                    _inst.url,
                                )
                            )
                        except Exception:
                            continue
                        if not _board:
                            continue
                        for _t in _board.get("tasks", []):
                            if _t.get("status") == "blocked":
                                _tid = _t.get("task_id", "")
                                if not _tid or _tid == "_meta":
                                    continue
                                try:
                                    await self.executor.update_agent_task(
                                        _inst.url, _tid,
                                        status="cancelled",
                                    )
                                    logger.info(
                                        "Cancelled stale blocked task "
                                        "%s on %s",
                                        _tid, _aid,
                                    )
                                except Exception as _exc:
                                    logger.warning(
                                        "Failed to cancel %s on %s: %s",
                                        _tid, _aid, _exc,
                                    )

            # Unblock dependent tasks on OTHER agents.  Both map and
            # set are canonicalised to lowercase — see the build site
            # for rationale.
            _completed_lower = _ckey(board_task_id)
            for blocked_nid, blocked_aid in dependents_map.get(
                _completed_lower, []
            ):
                _blocked_key = _ckey(blocked_nid)
                if _blocked_key in cross_blocks:
                    cross_blocks[_blocked_key].discard(_completed_lower)
                    if not cross_blocks[_blocked_key]:
                        # All cross-agent deps met — unblock
                        inst = self._agent_instances.get(blocked_aid)
                        if inst:
                            logger.info(
                                "Unblocking task %s on agent %s",
                                blocked_nid, blocked_aid,
                            )
                            ok = False
                            for _retry in range(3):
                                result = (
                                    await self.executor.update_agent_task(
                                        inst.url, blocked_nid,
                                        status="pending",
                                    )
                                )
                                if result is not None:
                                    ok = True
                                    break
                                await asyncio.sleep(1)
                            if ok:
                                cross_blocks.pop(_blocked_key, None)
                            else:
                                logger.error(
                                    "Failed to unblock %s on %s "
                                    "after 3 attempts — will retry "
                                    "on next task completion",
                                    blocked_nid, blocked_aid,
                                )
                                # Re-add the dep so next completion
                                # triggers another unblock attempt
                                cross_blocks[_blocked_key].add(
                                    "__retry__"
                                )
                        else:
                            cross_blocks.pop(_blocked_key, None)

            # Check for pending rollbacks (requirement deleted/modified
            # while this task was in_progress)
            if hasattr(self, "_watcher_ctx") and self._watcher_ctx:
                rb_info = self._watcher_ctx.pending_rollbacks.pop(
                    board_task_id, None,
                )
                if rb_info:
                    logger.info(
                        "Task %s completed but requirement was "
                        "removed/modified — inserting rollback",
                        board_task_id,
                    )
                    asyncio.create_task(
                        self._insert_rollback_task(
                            rb_info["agent_id"],
                            board_task_id,
                            rb_info.get("requirement_content", ""),
                            str(data.get("output", ""))[:300],
                            self._watcher_ctx,
                        )
                    )

            # Emit per-node output for downstream consumption
            node = remaining_nodes.get(board_task_id, {})
            aids = (
                node.get("assigned_agent_ids")
                or node.get("agent_ids")
                or []
            )
            agent_role = aids[0] if aids else ""
            all_outputs.append({
                "node_id": board_task_id,
                "agent_role": agent_role,
                "success": True,
                "output_text": str(data.get("output", ""))[:10_000],
                "artifacts": [],
                "usage": data.get("usage", {}),
                "error": "",
            })
            self._accumulate_usage(data.get("usage", {}))

        async def _on_board_task_failed(
            board_task_id: str, data: dict,
        ) -> None:
            """Called when an agent fails a board task."""
            # v115-2a: retry with exponential backoff before accepting failure
            node = remaining_nodes.get(board_task_id, {})
            aids = (
                node.get("assigned_agent_ids")
                or node.get("agent_ids")
                or []
            )
            agent_role = aids[0] if aids else ""
            retry_key = (agent_role, board_task_id)
            attempt = self._task_retry_counts.get(retry_key, 0)
            if attempt < _V115_MAX_RETRIES:
                delay = _V115_RETRY_BACKOFF[attempt]
                logger.warning(
                    "[v115-2a] task %s/%s failed (attempt %d/%d), "
                    "retry in %ds: %s",
                    agent_role, board_task_id,
                    attempt + 1, _V115_MAX_RETRIES + 1,
                    delay,
                    str(data.get("error", ""))[:200],
                )
                self._task_retry_counts[retry_key] = attempt + 1
                await asyncio.sleep(delay)
                await self._redispatch_task_v115(agent_role, board_task_id)
                return
            # Retries exhausted → fall through to existing failure handling
            # v115-2b: record for next-round plan injection
            self._record_task_failure(
                agent_role, board_task_id,
                str(data.get("error", ""))[:500],
            )

            self.sse.on_topology_update(board_task_id, "failed")
            if board_task_id in self.task_board.global_tasks:
                self.task_board.global_tasks[board_task_id].fail(
                    str(data.get("error", ""))[:200]
                )
            self._accumulate_usage(data.get("usage", {}))
            all_outputs.append({
                "node_id": board_task_id,
                "agent_role": agent_role,
                "success": False,
                "output_text": "",
                "artifacts": [],
                "usage": data.get("usage", {}),
                "error": str(data.get("error", ""))[:2000],
            })
            self._accumulate_usage(data.get("usage", {}))

        # --- Execute: board mode per agent, concurrently ---
        board_coros = []
        board_agents: list[str] = []
        for aid in agent_tasks_map:
            inst = self._agent_instances.get(aid)
            if not inst:
                # Mark all this agent's tasks as failed
                for td in agent_tasks_map[aid]:
                    all_outputs.append({
                        "node_id": td["task_id"],
                        "agent_role": aid,
                        "success": False,
                        "output_text": "",
                        "artifacts": [],
                        "usage": {},
                        "error": f"Agent {aid} not found",
                    })
                continue

            cfg = config_map.get(aid, {})

            # Mark all pending (non-blocked) tasks as running in topology
            for td in agent_tasks_map[aid]:
                if td["status"] == "pending":
                    self.sse.on_topology_update(
                        td["task_id"], "running",
                        started_at=datetime.now(timezone.utc).isoformat(),
                    )

            # Build supplementary context from the overall requirement
            context = self._build_context(
                {"requirement": self.requirement, "metadata": {}},
                self.requirement,
                all_outputs,
            )

            board_coros.append(
                self.executor.execute_board(
                    agent_url=inst.url,
                    agent_role=inst.role,
                    context=context,
                    on_task_complete=_on_board_task_complete,
                    on_task_failed=_on_board_task_failed,
                    agent_id=aid,
                )
            )
            board_agents.append(aid)

        if board_coros:
            self.sse.on_progress(
                phase="executing",
                message=(
                    f"Board execution started for {len(board_coros)} agent(s)"
                ),
            )

            # Start requirement change watcher concurrently
            watcher_task: asyncio.Task | None = None
            if self.api_client and self.config.get("conversation_id"):
                watcher_ctx = _RequirementWatcherContext(
                    conversation_id=str(self.config["conversation_id"]),
                    node_agent=node_agent,
                    agent_tasks_map=agent_tasks_map,
                    dependents_map=dependents_map,
                    cross_blocks=cross_blocks,
                    completed=completed,
                )
                # Build initial requirement task mapping from graph metadata
                for nid, tasks_list in agent_tasks_map.items():
                    for td in tasks_list:
                        meta = td.get("metadata", {})
                        rid = meta.get("parent_requirement_id", "")
                        if rid:
                            watcher_ctx.requirement_task_map.setdefault(
                                str(rid), [],
                            ).append(td["task_id"])
                # Make context accessible to callbacks
                self._watcher_ctx = watcher_ctx
                watcher_task = asyncio.create_task(
                    self._requirement_watcher(watcher_ctx)
                )
            else:
                self._watcher_ctx = None

            # Start AA chat loop (PokeBall) concurrently
            aa_chat_task: asyncio.Task | None = None
            if self.config.get("conversation_id"):
                aa_chat_task = asyncio.create_task(
                    self._aa_chat_loop(llm_config)
                )

            # Start external hint relay (Redis-based)
            hint_task = asyncio.create_task(
                _agent_hint_relay(self)
            )
            # Start supervisor (internal drift detection + auto-hint)
            supervisor_task = asyncio.create_task(
                _supervisor_loop(self)
            )

            # Deadlock watchdog: if every agent is parked in
            # "waiting for blocked tasks" and no new board-task
            # artifacts have arrived for STALL_WINDOW seconds, the
            # remaining blocked entries are phantoms (dep source
            # was skipped / deleted / never emitted).  Cancel them
            # so the board loops exit and gather() can return.
            _STALL_WINDOW = int(
                os.environ.get("WATCHDOG_STALL_SECONDS", "900"),
            )
            _last_recv_at = [time.monotonic()]

            _orig_on_board_task_complete = _on_board_task_complete

            async def _on_board_task_complete_wrapped(
                board_task_id: str, data: dict,
            ) -> None:
                _last_recv_at[0] = time.monotonic()
                await _orig_on_board_task_complete(
                    board_task_id, data,
                )

            # Re-bind callback in the coroutines we already built by
            # patching the _seen_task_ids hook is impractical; instead
            # run the watchdog purely based on taskboard polling.

            async def _watchdog_loop() -> None:
                while True:
                    await asyncio.sleep(60)
                    try:
                        idle_for = (
                            time.monotonic() - _last_recv_at[0]
                        )
                        if idle_for < _STALL_WINDOW:
                            continue
                        # Poll every live agent's taskboard.  We
                        # iterate self._agent_instances directly (not
                        # board_agents) because the two sets can drift
                        # on aid casing — board_agents captures the
                        # aid at execute time, while _agent_instances
                        # may store the canonical spawn-time id.  A
                        # missed agent (e.g. UI designer never polled)
                        # kept the deadlock invisible to watchdog.
                        all_stalled = True
                        to_cancel: list[tuple[str, list[str]]] = []
                        _live_agents = list(
                            self._agent_instances.items(),
                        )
                        if not _live_agents:
                            continue
                        for _aid, _inst in _live_agents:
                            if not _inst:
                                continue
                            _bd = (
                                await self.executor
                                .get_agent_taskboard(_inst.url)
                            )
                            if not _bd:
                                all_stalled = False
                                break
                            _tasks = _bd.get("tasks", [])
                            _pending = [
                                t for t in _tasks
                                if t.get("status") == "pending"
                                and t.get("task_id") != "_meta"
                            ]
                            _blocked = [
                                t.get("task_id", "") for t in _tasks
                                if t.get("status") == "blocked"
                                and t.get("task_id") != "_meta"
                            ]
                            if _pending:
                                all_stalled = False
                                break
                            if _blocked:
                                to_cancel.append((_aid, _blocked))
                        if not all_stalled or not to_cancel:
                            continue
                        logger.warning(
                            "[Watchdog] stall detected: idle=%.0fs, "
                            "all agents only have blocked tasks — "
                            "cancelling phantom deps",
                            idle_for,
                        )
                        for _aid, _tids in to_cancel:
                            _inst = self._agent_instances.get(_aid)
                            if not _inst:
                                continue
                            for _tid in _tids:
                                try:
                                    await (
                                        self.executor
                                        .update_agent_task(
                                            _inst.url, _tid,
                                            status="cancelled",
                                        )
                                    )
                                    logger.warning(
                                        "[Watchdog] cancelled %s "
                                        "on %s", _tid, _aid,
                                    )
                                except Exception as _exc:
                                    logger.warning(
                                        "[Watchdog] cancel %s failed: "
                                        "%s", _tid, _exc,
                                    )
                        # After a cancel pass, reset the timer and let
                        # agents exit the loop on their next poll.
                        _last_recv_at[0] = time.monotonic()
                    except asyncio.CancelledError:
                        raise
                    except Exception as _exc:
                        logger.warning(
                            "[Watchdog] iteration failed: %s", _exc,
                        )

            watchdog_task = asyncio.create_task(_watchdog_loop())

            board_results = await asyncio.gather(
                *board_coros, return_exceptions=True
            )
            watchdog_task.cancel()
            try:
                await watchdog_task
            except (asyncio.CancelledError, Exception):
                pass

            # --- Cancel background tasks ---
            hint_task.cancel()
            if aa_chat_task is not None:
                aa_chat_task.cancel()
                try:
                    await aa_chat_task
                except asyncio.CancelledError:
                    pass

            # --- Graceful watcher shutdown + post-execution rollback ---
            if watcher_task is not None:
                # Grace period: let watcher process any buffered events
                # before cancelling.  The debounce is 3s, so 5s gives
                # enough margin for the final event + API calls.
                _WATCHER_GRACE_SECONDS = 5
                try:
                    await asyncio.wait_for(
                        asyncio.shield(watcher_task),
                        timeout=_WATCHER_GRACE_SECONDS,
                    )
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass
                # Now cancel if still running
                if not watcher_task.done():
                    watcher_task.cancel()
                    try:
                        await watcher_task
                    except asyncio.CancelledError:
                        pass

                # Post-execution: check for pending_rollbacks that were
                # never consumed by _on_board_task_complete (race B).
                if self._watcher_ctx:
                    leftover = dict(self._watcher_ctx.pending_rollbacks)
                    if leftover:
                        logger.info(
                            "Post-execution: %d pending rollback(s) from "
                            "tasks that completed during watcher processing",
                            len(leftover),
                        )
                        for tid, rb_info in leftover.items():
                            await self._insert_rollback_task(
                                rb_info["agent_id"],
                                tid,
                                rb_info.get("requirement_content", ""),
                                "",  # output unavailable post-execution
                                self._watcher_ctx,
                            )

                    # Collect all rollback task IDs that were inserted
                    rollback_tids_by_agent: dict[str, list[str]] = {}
                    for tid, aid in self._watcher_ctx.node_agent.items():
                        if tid.startswith("rollback-"):
                            rollback_tids_by_agent.setdefault(
                                aid, [],
                            ).append(tid)

                    # Check which rollbacks are still pending (never
                    # executed because the agent's board loop exited).
                    for aid, rb_tids in rollback_tids_by_agent.items():
                        inst = self._agent_instances.get(aid)
                        if not inst:
                            continue
                        try:
                            board_data = (
                                await self.executor.get_agent_taskboard(
                                    inst.url,
                                )
                            )
                        except Exception:
                            continue
                        unexecuted = [
                            t for t in board_data.get("tasks", [])
                            if t["task_id"] in rb_tids
                            and t.get("status") == "pending"
                        ]
                        if unexecuted:
                            logger.info(
                                "Re-triggering agent %s for %d unexecuted "
                                "rollback task(s)",
                                aid, len(unexecuted),
                            )
                            try:
                                result = await asyncio.wait_for(
                                    self.executor.execute_board(
                                        agent_url=inst.url,
                                        agent_role=inst.role,
                                        context=(
                                            "Follow-up: execute remaining "
                                            "rollback tasks on your board."
                                        ),
                                        on_task_complete=(
                                            _on_board_task_complete
                                        ),
                                        on_task_failed=(
                                            _on_board_task_failed
                                        ),
                                        agent_id=aid,
                                    ),
                                    timeout=300,
                                )
                            except asyncio.TimeoutError:
                                logger.warning(
                                    "Rollback re-trigger timed out for "
                                    "agent %s", aid,
                                )
                            except Exception:
                                logger.exception(
                                    "Rollback re-trigger failed for "
                                    "agent %s", aid,
                                )

            for aid, res in zip(board_agents, board_results):
                if isinstance(res, Exception):
                    logger.error(
                        "Board execution failed for agent %s: %s", aid, res,
                    )
                elif isinstance(res, dict) and not res.get("success"):
                    logger.warning(
                        "Agent %s board completed with failures: %s",
                        aid, res.get("error", ""),
                    )

            # --- Post-board verify fallback ---
            # Check which agents failed to produce a startup manifest
            # during board execution.  For those, send a dedicated A2A
            # message with inline verify instructions.
            await self._post_board_verify_fallback(
                board_agents, config_map,
            )

        return all_outputs

    # ------------------------------------------------------------------
    # Post-board verify fallback
    # ------------------------------------------------------------------

    async def _post_board_verify_fallback(
        self,
        board_agents: list[str],
        config_map: dict[str, dict],
    ) -> None:
        """Check for missing manifests and re-trigger verify via A2A.

        After board execution completes, some agents may have skipped
        the verify step (no startup_manifest.json written, no service
        started).  This method detects the gap and sends a dedicated
        A2A message to each affected agent with inline verify
        instructions — a deterministic fallback that does not rely on
        skill invocation.
        """
        import glob as _glob

        if not self._use_delivery_repo:
            return

        # Build map: agent_id -> list of repo dirs it owns
        agent_repos: dict[str, list[str]] = {}
        for aid in board_agents:
            cfg = config_map.get(aid, {})
            role = cfg.get("role", aid)
            repos = []
            if self._repo_layout:
                repos = [
                    name for name, roles in self._repo_layout.items()
                    if role in roles or aid in roles or not roles
                ]
            if repos:
                agent_repos[aid] = repos

        # Check which agents have at least one manifest
        agents_missing_manifest: list[str] = []
        for aid in board_agents:
            repos = agent_repos.get(aid, [])
            has_manifest = False

            # Check in agent workspace
            agent_dir = f"/workspace/agent-{aid}"
            for repo_name in repos:
                manifest_path = os.path.join(
                    agent_dir, repo_name, "startup_manifest.json",
                )
                if os.path.isfile(manifest_path):
                    has_manifest = True
                    break

            # Also check shared dir
            if not has_manifest:
                shared_pattern = os.path.join(
                    self._shared_dir, f"startup_{aid}*.json",
                )
                if _glob.glob(shared_pattern):
                    has_manifest = True

            # Also check if agent wrote manifest with role name
            if not has_manifest:
                cfg = config_map.get(aid, {})
                role = cfg.get("role", "")
                if role:
                    shared_pattern2 = os.path.join(
                        self._shared_dir, f"startup_{role}*.json",
                    )
                    if _glob.glob(shared_pattern2):
                        has_manifest = True

            if not has_manifest:
                agents_missing_manifest.append(aid)

        if not agents_missing_manifest:
            logger.info(
                "[PostVerify] All %d agent(s) have manifests, "
                "no fallback needed",
                len(board_agents),
            )
            return

        logger.warning(
            "[PostVerify] %d/%d agent(s) missing manifest: %s — "
            "sending verify fallback",
            len(agents_missing_manifest),
            len(board_agents),
            agents_missing_manifest,
        )

        # Send verify fallback to each agent missing manifest
        verify_coros = []
        for aid in agents_missing_manifest:
            inst = self._agent_instances.get(aid)
            if not inst:
                logger.warning(
                    "[PostVerify] Agent %s not found, skipping", aid,
                )
                continue

            repos = agent_repos.get(aid, ["(unknown)"])
            repo_names = ", ".join(repos)

            verify_prompt = (
                "⚠️ 你还没有完成服务验证。请立即执行以下步骤：\n\n"
                f"你负责的仓库: {repo_names}\n\n"
                "## Step 1: 写 startup_manifest.json\n\n"
                f"在每个仓库根目录写 `startup_manifest.json`：\n"
                '```json\n'
                '{\n'
                '  "services": [{\n'
                '    "name": "服务名",\n'
                '    "cwd": ".",\n'
                '    "install": "npm install 或 pip install -r ...",\n'
                '    "build": "构建命令（可选）",\n'
                '    "start": "启动命令（必须绑定 0.0.0.0）",\n'
                '    "port": 端口号,\n'
                '    "health": "/health 或 /"\n'
                '  }]\n'
                '}\n'
                '```\n\n'
                "## Step 2: 安装、构建、启动\n\n"
                "```bash\n"
                "# 安装依赖\n"
                "{install_cmd}\n"
                "# 构建（如果需要）\n"
                "{build_cmd}\n"
                "# 杀掉旧进程，启动服务\n"
                "fuser -k {port}/tcp 2>/dev/null || true\n"
                "sleep 1\n"
                "stdbuf -oL -eL nohup {start_cmd} > /tmp/svc-test.log 2>&1 &\n"
                "sleep 3\n"
                "curl -sf http://localhost:{port}{health}\n"
                "```\n\n"
                "## Step 2.5: 端点完整性检查\n\n"
                "读 `/workspace/shared/contracts/api_spec.json`（如有），"
                "对每个端点跑 curl。**2xx/4xx 都算 OK，404/connection "
                "refused 必须修复**。前端则 `curl http://localhost:{port}/` "
                "验证 HTML 含预期关键词。\n\n"
                "## Step 3: 提交并推送\n\n"
                "```bash\n"
                "git add -A && git commit -m 'feat: add startup manifest'\n"
                "git pull --no-rebase origin main\n"
                "git push origin main\n"
                "```\n\n"
                "**这是最高优先级任务。验证通过后保持服务运行。**"
            )

            # Use the same timeout as the agent's task timeout so we
            # don't cut the agent off prematurely.  Falls back to 1200s
            # (the default CLAUDE_CODE_TASK_TIMEOUT).
            _verify_timeout = int(
                os.environ.get("CLAUDE_CODE_TASK_TIMEOUT", "0") or "0"
            ) or 1200

            async def _run_verify(
                _aid: str, _inst: object, _prompt: str,
            ) -> None:
                try:
                    result = await asyncio.wait_for(
                        self.executor.execute_node(
                            f"{_aid}/post-verify",
                            _inst.url,
                            _inst.role,
                            _prompt,
                        ),
                        timeout=_verify_timeout,
                    )
                    success = result.get("success", False)
                    logger.info(
                        "[PostVerify] Agent %s verify %s",
                        _aid, "OK" if success else "FAILED",
                    )
                except asyncio.TimeoutError:
                    logger.warning(
                        "[PostVerify] Agent %s verify timed out", _aid,
                    )
                except Exception:
                    logger.exception(
                        "[PostVerify] Agent %s verify error", _aid,
                    )

            verify_coros.append(
                _run_verify(aid, inst, verify_prompt)
            )

        if verify_coros:
            self.sse.on_progress(
                phase="verify-fallback",
                message=(
                    f"Verify fallback: {len(verify_coros)} agent(s) "
                    "missing manifest"
                ),
            )
            await asyncio.gather(*verify_coros, return_exceptions=True)
            logger.info(
                "[PostVerify] Fallback complete for %d agent(s)",
                len(verify_coros),
            )

    # ------------------------------------------------------------------
    # AA Chat Loop (PokeBall execution-time chat)
    # ------------------------------------------------------------------

    async def _aa_chat_loop(self, llm_config: dict) -> None:
        """Listen for user messages via Redis, query taskboard, call LLM, output proposal."""
        redis_url = os.environ.get("REDIS_URL", "")
        if not redis_url:
            logger.info("No REDIS_URL — AA chat loop disabled")
            return

        queue_key = f"aa_chat:{self.execution_round_id}"
        logger.info("AA chat loop listening on %s", queue_key)

        try:
            import redis as _redis

            client = _redis.from_url(redis_url)
            while True:
                # BRPOP with 2s timeout to allow cooperative cancellation
                result = await asyncio.to_thread(client.brpop, queue_key, timeout=2)
                if not result:
                    continue
                try:
                    msg = json.loads(result[1])
                    await self._process_aa_chat(msg, llm_config)
                except Exception:
                    logger.exception("Error processing AA chat message")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("AA chat loop fatal error")
        finally:
            try:
                client.close()
            except Exception:
                pass

    async def _process_aa_chat(self, msg: dict, llm_config: dict) -> None:
        """Process a single user chat message: gather context, call LLM, cache proposal."""
        user_content = msg["content"]
        conversation_id = msg.get("conversation_id", "")

        # 1. Gather execution context from agent taskboards
        context = await self._gather_execution_context()

        # 2. Fetch current requirements via API client
        requirements: list[dict] = []
        if self.api_client and conversation_id:
            try:
                requirements = await self.api_client.get_requirements(
                    conversation_id,
                )
            except Exception:
                logger.warning("Failed to fetch requirements for AA chat")

        # 3. Analyze via an in-container Claude Code run (ClaudeRunner) — the
        #    same mechanism acceptance re-verify uses — instead of an in-process
        #    forced-tool_use LLM call. Claude emits a JSON block we parse; this
        #    sidesteps GLM-4.7's unreliable tool_use serialization.
        proposal = await self._aa_analyze_via_claude(
            user_content, requirements, context, llm_config,
        )
        if not proposal:
            # Analysis failed (Claude unavailable / unparseable). Surface an
            # error so the front-end stops spinning — do NOT fall back to the
            # GLM forced-tool_use path (the root cause we removed).
            self.sse._publish("aa_chat_error", {
                "conversation_id": conversation_id,
                "message": "需求分析未能生成提案，请重试或换种说法。",
            })
            return

        # 4. Cache proposal in Redis (TTL 30 minutes)
        import uuid

        proposal_id = str(uuid.uuid4())
        proposal["proposal_id"] = proposal_id

        redis_url = os.environ.get("REDIS_URL", "")
        if redis_url:
            import redis as _redis

            client = _redis.from_url(redis_url)
            client.setex(
                f"aa_proposal:{proposal_id}", 1800, json.dumps(proposal),
            )
            client.close()

        # 5. Publish proposal via SSE
        self.sse._publish("aa_proposal", proposal)

    async def _gather_execution_context(self) -> dict:
        """Query agent taskboards for current execution state."""
        context: dict[str, Any] = {"agents": {}}
        for agent_id, inst in self._agent_instances.items():
            try:
                url = getattr(inst, "url", None) or getattr(inst, "base_url", "")
                if url:
                    board = await self.executor.get_agent_taskboard(url)
                    context["agents"][agent_id] = {
                        "role": getattr(inst, "role", ""),
                        "tasks": board.get("tasks", []),
                    }
            except Exception:
                pass
        return context

    def _aa_skill_guidance(self) -> str:
        """Return the AA requirement-change analysis spec + strict JSON
        contract, injected into the in-container Claude Code prompt.

        Inlined on purpose (NOT read from ``backend/skills/``): that directory
        is the *built-in agent skill* tree — ``_install_builtin_skills`` copies
        every SKILL.md there into every worker agent's home, so an aa_analysis
        skill placed there would pollute all domain agents. This spec is
        orchestrator-side (it drives the Manager-container ClaudeRunner call),
        not an agent skill, so it lives here.
        """
        return (
            "# 需求变更分析（AA）\n"
            "你是执行中的 AA（Assistant Agent）。用户在项目执行期间发来一句补充/"
            "修改/取消诉求；请结合当前需求列表与执行状态，判断该转成哪些需求变更，"
            "产出结构化提案供用户确认。可用 Read/Grep 读取 cwd 下的最新代码佐证。\n\n"
            "## 输出（必须严格遵守）\n"
            "分析后**最后只输出一个** ```json 代码块；不要输出多个 JSON，不要在 "
            "JSON 之后再写解释:\n"
            "```json\n"
            "{\n"
            '  "explanation": "对本次变更的简要说明（中文 1-3 句）",\n'
            '  "changes": [\n'
            '    {\n'
            '      "action": "create | update | cancel | keep",\n'
            '      "requirement_id": 123,\n'
            '      "new_content": "变更后的需求内容（create/update 必填）",\n'
            '      "new_delivery_standards": ["验收标准1", "验收标准2"],\n'
            '      "reason": "变更理由（cancel 必填）",\n'
            '      "impact": "预估影响（可选）"\n'
            '    }\n'
            '  ]\n'
            "}\n"
            "```\n\n"
            "## 规则\n"
            "- action **只能**是 create / update / cancel / keep —— 不要用 "
            "modify / add / remove / change 等其它词\n"
            "- create: 新需求，requirement_id 填 null，必须有 new_content\n"
            "- update: 改现有需求，requirement_id 填该 id，必须有 new_content\n"
            "- cancel: 取消现有需求，requirement_id 填 id，必须有 reason\n"
            "- keep: 不变（一般无需输出）\n"
            "- requirement_id 必须来自给定的当前需求列表；新建一律用 null\n"
            "- 只针对用户这次诉求做最小必要变更；无关需求不要动\n"
            "- 禁止编造：变更要能从「用户消息 + 现有需求 + 代码」推导\n"
        )

    async def _aa_analyze_via_claude(
        self,
        user_content: str,
        requirements: list[dict],
        context: dict,
        llm_config: dict,
    ) -> dict | None:
        """Produce a requirement-change proposal by running an in-container
        Claude Code (``ClaudeRunner``) — the same mechanism acceptance
        re-verify uses — and parsing the JSON block it emits.

        Replaces the former in-process ``_call_aa_llm`` which forced a
        ``tool_choice`` on the agent LLM (GLM-4.7); GLM's tool_use
        serialization ignored the input_schema and produced malformed
        proposals (action="modify", invented fields). Letting Claude Code
        write a JSON block (then parsing + normalizing it) sidesteps that.

        Args:
            user_content (`str`):
                The user's in-execution chat message.
            requirements (`list[dict]`):
                Current requirements (id / content / delivery_standards).
            context (`dict`):
                Execution context from agent taskboards (read-only reference).
            llm_config (`dict`):
                LLM credentials (anthropic_api_key / anthropic_base_url /
                model).

        Returns:
            `dict | None`:
                Parsed proposal ``{explanation, changes, version}``, or
                ``None`` if Claude Code is unavailable or its output cannot be
                parsed into a usable proposal.
        """
        try:
            from claude_runner import ClaudeRunner
        except ImportError:
            logger.warning("[AA] claude_runner unavailable — cannot analyze")
            return None

        req_lines = []
        for r in requirements:
            rid = r.get("id", "?")
            content = r.get("content", "")
            ds = r.get("delivery_standards", [])
            ds_str = "; ".join(
                d.get("content", d) if isinstance(d, dict) else str(d)
                for d in ds
            )
            req_lines.append(f"- [REQ-{rid}] {content}（验收标准: {ds_str}）")

        agent_lines = []
        for aid, info in context.get("agents", {}).items():
            role = info.get("role", aid)
            tasks = info.get("tasks", [])
            agent_lines.append(f"- {role}: {len(tasks)} 个任务")

        prompt = (
            self._aa_skill_guidance()
            + "\n\n## 用户消息\n" + user_content
            + "\n\n## 当前需求列表\n"
            + ("\n".join(req_lines) if req_lines else "(无)")
            + "\n\n## 执行上下文（只读参考）\n"
            + ("\n".join(agent_lines) if agent_lines else "(无)")
            + "\n\n请据此分析，并在最后只输出一个 ```json 代码块。"
        )

        try:
            runner = ClaudeRunner(sse=self.sse)
            result = await runner.run(
                prompt,
                cwd=self.workspace.repo_dir,
                model=llm_config.get("model", ""),
                max_turns=12,
                idle_timeout=180,
                api_key=llm_config.get("anthropic_api_key", ""),
                base_url=llm_config.get("anthropic_base_url", ""),
                phase="aa-analysis",
                disable_thinking=llm_config.get("disable_thinking", False),
            )
        except Exception:
            logger.exception("[AA] ClaudeRunner.run failed")
            return None

        return self._parse_aa_proposal((result.text or "").strip())

    @staticmethod
    def _parse_aa_proposal(text: str) -> dict | None:
        """Extract + normalize a requirement-change proposal from Claude text.

        Accepts a ```json``` fenced block (preferred, last one wins) or a bare
        top-level object. Normalizes each change to the schema
        ``confirm_proposal`` expects (action ∈ create/update/cancel/keep),
        coercing common aliases (modify→update, add→create, delete→cancel).

        Args:
            text (`str`):
                Claude Code's final textual output.

        Returns:
            `dict | None`:
                ``{explanation, changes, version}`` or ``None`` if no usable
                proposal can be extracted.
        """
        import re as _re

        if not text:
            return None

        candidate = ""
        for block in reversed(
            _re.findall(r"```(?:json)?\s*([\s\S]*?)```", text)
        ):
            if "{" in block:
                candidate = block.strip()
                break
        if not candidate:
            m = _re.search(r"\{[\s\S]*\}", text)
            if m:
                candidate = m.group()
        if not candidate:
            return None

        try:
            data = json.loads(candidate)
        except (json.JSONDecodeError, ValueError):
            try:
                from json_repair import repair_json
                data = repair_json(candidate, return_objects=True)
            except Exception:
                return None
        if not isinstance(data, dict):
            return None

        raw_changes = data.get("changes")
        if not isinstance(raw_changes, list):
            raw_changes = []

        valid = {"create", "update", "cancel", "keep"}
        alias = {
            "modify": "update", "change": "update", "edit": "update",
            "add": "create", "new": "create",
            "remove": "cancel", "delete": "cancel", "drop": "cancel",
        }
        changes: list[dict] = []
        for ch in raw_changes:
            if not isinstance(ch, dict):
                continue
            action = str(ch.get("action", "")).strip().lower()
            action = alias.get(action, action)
            if action not in valid:
                action = "update"
            out: dict[str, Any] = {"action": action}
            rid = ch.get("requirement_id", ch.get("id"))
            out["requirement_id"] = rid if isinstance(rid, int) else None
            new_content = (
                ch.get("new_content") or ch.get("new_value")
                or ch.get("content") or ""
            )
            if new_content:
                out["new_content"] = str(new_content)
            nds = (
                ch.get("new_delivery_standards")
                or ch.get("delivery_standards")
            )
            if isinstance(nds, list):
                out["new_delivery_standards"] = [str(x) for x in nds]
            if ch.get("reason"):
                out["reason"] = str(ch["reason"])
            if ch.get("impact"):
                out["impact"] = str(ch["impact"])
            changes.append(out)

        explanation = str(data.get("explanation", "")).strip()
        if not explanation and not changes:
            return None
        return {
            "explanation": explanation or "已根据你的反馈整理需求变更。",
            "changes": changes,
            "version": 1,
        }

    # ------------------------------------------------------------------
    # Requirement change watcher (Redis Pub/Sub)
    # ------------------------------------------------------------------

    async def _requirement_watcher(
        self,
        ctx: "_RequirementWatcherContext",
    ) -> None:
        """Subscribe to execution channel and handle requirement changes.

        Runs as a concurrent asyncio task alongside board execution.
        Filters for ``requirement_changed`` events and delegates to
        :meth:`_handle_requirement_change`.
        """
        redis_url = os.environ.get("REDIS_URL", "")
        if not redis_url:
            logger.info("No REDIS_URL — requirement watcher disabled")
            return

        channel = _make_channel("execution", self.execution_round_id)
        logger.info("Requirement watcher subscribing to %s", channel)

        try:
            import redis as _redis

            client = _redis.from_url(redis_url)
            pubsub = client.pubsub()
            pubsub.subscribe(channel)
        except Exception as exc:
            logger.warning("Requirement watcher Redis connect failed: %s", exc)
            return

        # Debounce: wait before processing to batch rapid changes
        _DEBOUNCE_SECONDS = 3.0
        pending_event: dict | None = None
        last_event_time: float = 0

        try:
            while True:
                msg = await asyncio.to_thread(
                    pubsub.get_message, ignore_subscribe_messages=True,
                    timeout=2.0,
                )
                if msg and msg.get("type") == "message":
                    try:
                        event = json.loads(msg["data"])
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if event.get("type") == "requirement_changed":
                        pending_event = event
                        last_event_time = time.monotonic()

                # Process debounced event
                if (
                    pending_event is not None
                    and time.monotonic() - last_event_time >= _DEBOUNCE_SECONDS
                ):
                    try:
                        await self._handle_requirement_change(
                            pending_event["data"], ctx,
                        )
                    except Exception:
                        logger.exception("Failed to handle requirement change")
                    pending_event = None

        except asyncio.CancelledError:
            # Process any remaining buffered event before exit
            if pending_event is not None:
                try:
                    await self._handle_requirement_change(
                        pending_event["data"], ctx,
                    )
                except Exception:
                    logger.exception(
                        "Failed to handle final requirement change"
                    )
            raise
        finally:
            try:
                pubsub.unsubscribe()
                pubsub.close()
                client.close()
            except Exception:
                pass

    async def _handle_requirement_change(
        self,
        event_data: dict,
        ctx: "_RequirementWatcherContext",
    ) -> None:
        """Process a requirement change event.

        Fetches the current requirement list from Django and diffs against
        the known set.  Dispatches to specific handlers:
        - created: assign to agent + insert new tasks
        - deleted: cancel pending tasks + insert rollback tasks
        - updated: cancel pending + rollback completed + insert new tasks

        Args:
            event_data: The ``data`` payload from the requirement_changed event.
            ctx: Shared mutable context for the watcher.
        """
        if not self.api_client:
            return

        change_type = event_data.get("change_type", "")
        req_id = str(event_data.get("requirement_id", ""))
        logger.info(
            "Requirement change: %s id=%s", change_type, req_id,
        )

        self.sse.on_progress(
            phase="requirement_change",
            message=f"Requirement {change_type}: {req_id}",
        )

        # Fetch current full requirement list for diff
        try:
            current_reqs = await self.api_client.get_requirements(
                ctx.conversation_id,
            )
        except Exception:
            logger.exception("Failed to fetch requirements for diff")
            return

        current_ids = {str(r["id"]) for r in current_reqs}
        known_ids = set(ctx.known_requirement_ids)

        added = [r for r in current_reqs if str(r["id"]) not in known_ids]
        removed = [rid for rid in known_ids if rid not in current_ids]

        if added:
            await self._handle_new_requirements(added, ctx)
        if removed:
            await self._handle_removed_requirements(removed, ctx)

        # Handle updated (known ID still exists but content may have changed)
        if change_type == "updated" and req_id in known_ids and req_id in current_ids:
            updated_req = next(
                (r for r in current_reqs if str(r["id"]) == req_id), None,
            )
            if updated_req:
                await self._handle_modified_requirement(updated_req, ctx)

        # Update known state
        ctx.known_requirement_ids = {str(r["id"]) for r in current_reqs}
        ctx.known_requirements = {str(r["id"]): r for r in current_reqs}

    async def _handle_new_requirements(
        self,
        new_reqs: list[dict],
        ctx: "_RequirementWatcherContext",
    ) -> None:
        """Handle newly added requirements by creating tasks on agents.

        Uses simple tag-matching against running agents (no full AA cycle).
        """
        for req in new_reqs:
            req_id = str(req["id"])
            content = req.get("content", "")
            logger.info("New requirement %s: %s", req_id, content[:80])

            # Simple agent selection: assign to the first available agent
            # (container has limited agents; full AA is overkill here)
            target_agent_id = self._select_agent_for_requirement(req, ctx)
            if not target_agent_id:
                logger.warning(
                    "No agent available for new requirement %s", req_id,
                )
                continue

            inst = self._agent_instances.get(target_agent_id)
            if not inst:
                continue

            task_id = f"hotfix-req{req_id}-{target_agent_id}"
            task_dict = {
                "task_id": task_id,
                "description": content[:500],
                "status": "pending",
                "metadata": {
                    "requirement_id": req_id,
                    "change_type": "new_requirement",
                },
            }

            try:
                await self.executor.insert_tasks_to_agent(
                    inst.url, [task_dict], after_task_id=None,
                )
                # Track mapping
                ctx.requirement_task_map.setdefault(req_id, []).append(task_id)
                ctx.node_agent[task_id] = target_agent_id
                logger.info(
                    "Inserted task %s on agent %s for new requirement",
                    task_id, target_agent_id,
                )
            except Exception:
                logger.exception(
                    "Failed to insert task for new requirement %s", req_id,
                )

    async def _handle_removed_requirements(
        self,
        removed_ids: list[str],
        ctx: "_RequirementWatcherContext",
    ) -> None:
        """Handle removed requirements.

        - pending/blocked tasks: mark cancelled (agent skips)
        - completed tasks: insert rollback task on same agent
        - in_progress tasks: leave alone, insert rollback after completion
        """
        for req_id in removed_ids:
            task_ids = ctx.requirement_task_map.get(req_id, [])
            if not task_ids:
                # Try to find tasks by metadata scan on boards
                task_ids = self._find_tasks_for_requirement(req_id, ctx)

            req_content = ""
            known_req = ctx.known_requirements.get(req_id)
            if known_req:
                req_content = known_req.get("content", "")

            for tid in task_ids:
                agent_id = ctx.node_agent.get(tid, "")
                inst = self._agent_instances.get(agent_id)
                if not inst:
                    continue

                # Get task status from agent board
                try:
                    board_data = await self.executor.get_agent_taskboard(
                        inst.url,
                    )
                    task_info = next(
                        (t for t in board_data.get("tasks", [])
                         if t["task_id"] == tid),
                        None,
                    )
                except Exception:
                    logger.warning("Failed to get board for agent %s", agent_id)
                    continue

                if not task_info:
                    continue

                status = task_info.get("status", "")

                if status in ("pending", "blocked"):
                    # Cancel — agent will skip
                    try:
                        await self.executor.update_agent_task(
                            inst.url, tid, status="cancelled",
                        )
                        logger.info("Cancelled task %s (was %s)", tid, status)
                    except Exception:
                        logger.warning("Failed to cancel task %s", tid)

                elif status == "completed":
                    # Insert rollback task
                    output = task_info.get("output", "")
                    await self._insert_rollback_task(
                        agent_id, tid, req_content, output, ctx,
                    )

                elif status == "in_progress":
                    # Check if the task actually completed during the
                    # debounce window (race: board callback already fired
                    # before watcher processed the event).
                    if tid in ctx.completed:
                        output = task_info.get("output", "")
                        await self._insert_rollback_task(
                            agent_id, tid, req_content, output, ctx,
                        )
                    else:
                        # Genuinely in progress — defer rollback to the
                        # _on_board_task_complete callback.
                        ctx.pending_rollbacks.setdefault(tid, {
                            "requirement_id": req_id,
                            "requirement_content": req_content,
                            "agent_id": agent_id,
                        })

    async def _handle_modified_requirement(
        self,
        updated_req: dict,
        ctx: "_RequirementWatcherContext",
    ) -> None:
        """Handle a modified requirement.

        - Cancel pending/blocked tasks for old version
        - Insert rollback tasks for completed tasks
        - Insert new tasks with updated content
        """
        req_id = str(updated_req["id"])
        new_content = updated_req.get("content", "")

        task_ids = ctx.requirement_task_map.get(req_id, [])
        if not task_ids:
            task_ids = self._find_tasks_for_requirement(req_id, ctx)

        old_content = ""
        known_req = ctx.known_requirements.get(req_id)
        if known_req:
            old_content = known_req.get("content", "")

        # If content hasn't changed, skip
        if old_content == new_content:
            return

        logger.info(
            "Requirement %s modified, processing %d existing tasks",
            req_id, len(task_ids),
        )

        rollback_needed = False
        for tid in task_ids:
            agent_id = ctx.node_agent.get(tid, "")
            inst = self._agent_instances.get(agent_id)
            if not inst:
                continue

            try:
                board_data = await self.executor.get_agent_taskboard(inst.url)
                task_info = next(
                    (t for t in board_data.get("tasks", [])
                     if t["task_id"] == tid),
                    None,
                )
            except Exception:
                continue

            if not task_info:
                continue

            status = task_info.get("status", "")

            if status in ("pending", "blocked"):
                try:
                    await self.executor.update_agent_task(
                        inst.url, tid, status="cancelled",
                    )
                except Exception:
                    pass

            elif status == "completed":
                rollback_needed = True
                output = task_info.get("output", "")
                await self._insert_rollback_task(
                    agent_id, tid, old_content, output, ctx,
                )

            elif status == "in_progress":
                if tid in ctx.completed:
                    rollback_needed = True
                    output = task_info.get("output", "")
                    await self._insert_rollback_task(
                        agent_id, tid, old_content, output, ctx,
                    )
                else:
                    ctx.pending_rollbacks.setdefault(tid, {
                        "requirement_id": req_id,
                        "requirement_content": old_content,
                        "agent_id": agent_id,
                    })

        # Insert new tasks with updated content
        target_agent_id = self._select_agent_for_requirement(
            updated_req, ctx,
        )
        if not target_agent_id:
            return

        inst = self._agent_instances.get(target_agent_id)
        if not inst:
            return

        new_task_id = f"hotfix-req{req_id}-v2-{target_agent_id}"
        task_dict = {
            "task_id": new_task_id,
            "description": new_content[:500],
            "status": "pending",
            "metadata": {
                "requirement_id": req_id,
                "change_type": "updated_requirement",
            },
        }

        try:
            await self.executor.insert_tasks_to_agent(
                inst.url, [task_dict], after_task_id=None,
            )
            ctx.requirement_task_map.setdefault(req_id, []).append(
                new_task_id,
            )
            ctx.node_agent[new_task_id] = target_agent_id
        except Exception:
            logger.exception(
                "Failed to insert updated task for requirement %s", req_id,
            )

    async def _insert_rollback_task(
        self,
        agent_id: str,
        original_task_id: str,
        requirement_content: str,
        task_output: str,
        ctx: "_RequirementWatcherContext",
    ) -> None:
        """Insert a rollback task for a completed task whose requirement was
        removed or modified.
        """
        inst = self._agent_instances.get(agent_id)
        if not inst:
            return

        rollback_id = f"rollback-{original_task_id}"
        description = (
            f"Rollback task {original_task_id}.\n\n"
            f"The original requirement has been removed or changed.\n"
            f"Original requirement: {requirement_content[:300]}\n"
            f"Original task output: {task_output[:300]}\n\n"
            f"Please revert or remove the files and code changes "
            f"produced by the original task."
        )

        task_dict = {
            "task_id": rollback_id,
            "description": description,
            "status": "pending",
            "metadata": {
                "type": "rollback",
                "rollback_for": original_task_id,
            },
        }

        try:
            await self.executor.insert_tasks_to_agent(
                inst.url, [task_dict], after_task_id=None,
            )
            ctx.node_agent[rollback_id] = agent_id
            logger.info(
                "Inserted rollback task %s on agent %s",
                rollback_id, agent_id,
            )
        except Exception:
            logger.exception(
                "Failed to insert rollback task for %s", original_task_id,
            )

    def _select_agent_for_requirement(
        self,
        req: dict,
        ctx: "_RequirementWatcherContext",
    ) -> str | None:
        """Simple agent selection for a hot-inserted requirement.

        Uses the agent with the fewest tasks. Full AA is not run because
        the container has a fixed set of agents.

        Returns:
            Agent ID or None.
        """
        if not ctx.agent_tasks_map:
            return None
        # Pick agent with fewest total tasks
        best_aid = min(
            ctx.agent_tasks_map.keys(),
            key=lambda aid: len(ctx.agent_tasks_map.get(aid, [])),
        )
        return best_aid

    @staticmethod
    def _find_tasks_for_requirement(
        req_id: str,
        ctx: "_RequirementWatcherContext",
    ) -> list[str]:
        """Find task IDs associated with a requirement from the task map."""
        return ctx.requirement_task_map.get(req_id, [])

    # ------------------------------------------------------------------
    # Task-level validation
    # ------------------------------------------------------------------

    @staticmethod
    def _check_output_errors(output_text: str) -> str | None:
        """Check agent output for error markers.

        Returns:
            Error description if found, None if output looks clean.
        """
        if not output_text:
            return None

        if "[ERROR]" in output_text:
            idx = output_text.find("[ERROR]")
            snippet = output_text[idx : idx + 300].split("\n")[0]
            return f"Agent reported error: {snippet}"

        if "[TIMEOUT:STALLED]" in output_text:
            idx = output_text.find("[TIMEOUT:STALLED]")
            snippet = output_text[idx : idx + 300].split("\n")[0]
            return f"Task stalled: {snippet}"

        return None

    async def _validate_and_retry(
        self,
        output: dict[str, Any],
        node_id: str,
        instance: Any,
        node: dict,
    ) -> dict[str, Any]:
        """Validate task output and retry once if errors are detected.

        Checks for [ERROR] or [TIMEOUT:STALLED] markers in the output.
        If found, sends a fix prompt to the same agent and returns the
        new output. Only retries once — not a loop.

        Args:
            output: Result dict from execute_node.
            node_id: TaskGraph node ID.
            instance: Running AgentInstance.
            node: TaskGraph node dict.

        Returns:
            Original or fixed output dict.
        """
        if not output["success"]:
            return output

        error_desc = self._check_output_errors(output.get("output_text", ""))
        if not error_desc:
            return output

        logger.info(
            "[%s] Task-level validation failed: %s — sending fix task",
            node_id, error_desc[:100],
        )
        self.sse.on_agent_status(
            node_id, output.get("agent_role", ""),
            "working", f"Fixing: {error_desc[:80]}...",
        )

        requirement = node.get("requirement", "")
        if isinstance(requirement, dict):
            requirement = (
                requirement.get("description")
                or requirement.get("notes")
                or str(requirement)
            )

        fix_prompt = (
            "## Fix Required\n\n"
            f"Your previous output for task `{node_id}` contained an error:\n\n"
            f"> {error_desc}\n\n"
            f"## Original Requirement\n\n{requirement}\n\n"
            "## Instructions\n\n"
            "1. Analyze the error and fix the root cause\n"
            "2. Run verification commands to confirm the fix works\n"
            "3. Commit your changes\n\n"
            "Only fix the error — do not rewrite unrelated code."
        )

        try:
            fix_output = await self.executor.execute_node(
                node_id=f"{node_id}-fix",
                agent_url=instance.url,
                agent_role=instance.role,
                context=fix_prompt,
            )
            if fix_output["success"]:
                # Check the fix output for errors too (but no more retries)
                fix_error = self._check_output_errors(
                    fix_output.get("output_text", "")
                )
                if fix_error:
                    logger.warning(
                        "[%s] Fix attempt still has errors: %s",
                        node_id, fix_error[:100],
                    )
                    # Mark original as failed since fix didn't help
                    output["success"] = False
                    output["error"] = error_desc
                    return output

                logger.info("[%s] Fix succeeded", node_id)
                # Merge fix info into original output
                output["output_text"] += (
                    "\n\n--- Fix Applied ---\n"
                    + fix_output.get("output_text", "")
                )
                return output

            logger.warning("[%s] Fix task failed", node_id)
            output["success"] = False
            output["error"] = error_desc
            return output

        except Exception as exc:
            logger.warning(
                "[%s] Fix task exception: %s", node_id, exc,
            )
            output["success"] = False
            output["error"] = error_desc
            return output

    # ------------------------------------------------------------------
    # Phase B.4: Team Consensus (Manager-guided Parallel Roundtable)
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_json_from_text(text: str) -> dict | None:
        """Extract the first JSON object from LLM output text.

        Handles ``\u0060\u0060\u0060json`` fenced blocks and bare JSON.

        Returns:
            Parsed dict on success, ``None`` on failure.
        """
        import re

        text = re.sub(
            r"<think>.*?</think>", "", text, flags=re.DOTALL,
        ).strip()
        # Strip XML-like wrapper tags (DashScope tool_call format)
        text = re.sub(
            r"</?(?:tool_call|function[^>]*)>",
            "", text, flags=re.DOTALL,
        ).strip()
        # Try fenced code block
        m = re.search(r"```(?:json)?\s*\n(.*?)\n```", text, re.DOTALL)
        if m:
            try:
                return json.loads(m.group(1))
            except json.JSONDecodeError:
                pass
        # Try bare JSON
        try:
            return json.loads(text.strip())
        except (json.JSONDecodeError, ValueError):
            pass
        # Try extracting first {…} block (handles surrounding text)
        m = re.search(r"\{", text)
        if m:
            # Find matching closing brace
            depth, start = 0, m.start()
            for i in range(start, len(text)):
                if text[i] == "{":
                    depth += 1
                elif text[i] == "}":
                    depth -= 1
                    if depth == 0:
                        try:
                            return json.loads(text[start:i + 1])
                        except json.JSONDecodeError:
                            break
        return None

    async def _run_consensus(
        self,
        work_nodes: list[dict],
        config_map: dict[str, dict],
        llm_config: dict,
        *,
        acceptance_feedback: list[str] | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, dict] | None]:
        """Run Manager-guided Parallel Roundtable consensus + planning.

        Agents discuss architecture and create execution plans via
        parallel LLM calls.  A Manager LLM synthesises views, resolves
        conflicts, and produces ``project_spec`` + per-agent plans.

        Rounds:
            1. Open discussion — architecture + task outline
            2. Manager synthesis — resolve conflicts, produce spec
            3. Conflict resolution (conditional)
            4. Agent planning — detailed subtask plans
            5. Local validation — file conflict + coverage check

        Args:
            work_nodes: Non-scaffold task nodes from the graph.
            config_map: agent_id -> agent config dict.
            llm_config: LLM credentials.
            acceptance_feedback: Feedback strings from previous round
                (retry mode only).

        Returns:
            Tuple of (project_spec, agent_plans_raw).  Either may be
            ``None`` on failure.
        """
        is_fix_round = bool(acceptance_feedback)
        # P-G.5 方案 C: previously skipped when ``len(work_nodes) < 2`` —
        # but a 1-requirement round still needs R4 to produce a plan
        # (and to call ``lookup_skills`` for Phase B.2-skills). Only
        # hard-skip when there is nothing to plan at all.
        if not work_nodes and not is_fix_round:
            return None, None

        import anthropic

        base_url = llm_config.get("anthropic_base_url", "")
        api_key = llm_config.get("anthropic_api_key", "")
        # Consensus needs a general-purpose model with strong tool_use,
        # not a coding-specialized model.  Fall back to env var.
        model = (
            self.config.get("consensus_model")
            or os.environ.get("CONSENSUS_MODEL")
            or os.environ.get("SANDBOX_CLAUDE_CODE_MODEL")
            or llm_config.get("model", "")
        )
        # [v120-B] Detect fix round: acceptance_feedback is non-empty on
        # R2+ re-runs. Used below to switch _agent_plan into delta mode
        # (skip consensus_json / all_reqs_text / others / 已有代码) —
        # round 141/142 R2 PlanCall ballooned to 85-128K chars and
        # triggered DashScope silent hang. Delta brings it to ~10-15K.
        is_fix_round = bool(acceptance_feedback)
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
        logger.info("Consensus: using model %s", model)

        client = anthropic.AsyncAnthropic(
            base_url=base_url, api_key=api_key,
        )

        async def _call_llm(
            prompt: str, system: str = "", max_tokens: int = 4096,
        ) -> str:
            """Single LLM call with 429 retry."""
            max_retries = 3
            for attempt in range(max_retries):
                try:
                    kwargs: dict[str, Any] = {
                        "model": model,
                        "max_tokens": max_tokens,
                        "messages": [
                            {"role": "user", "content": prompt},
                        ],
                    }
                    if system:
                        kwargs["system"] = system
                    resp = await asyncio.wait_for(
                        client.messages.create(**kwargs),
                        timeout=180,
                    )
                    return " ".join(
                        b.text
                        for b in resp.content
                        if b.type == "text"
                    )
                except Exception as exc:
                    err_str = str(exc)
                    retryable = (
                        "429" in err_str
                        or "timeout" in err_str.lower()
                        or "TimeoutError" in type(exc).__name__
                    )
                    if retryable and attempt < max_retries - 1:
                        wait = 2 ** attempt + 1
                        logger.info(
                            "Consensus: %s, retry in %ds "
                            "(attempt %d/%d)",
                            type(exc).__name__,
                            wait, attempt + 1, max_retries,
                        )
                        await asyncio.sleep(wait)
                        continue
                    logger.warning(
                        "Consensus LLM call failed: %r",
                        exc, exc_info=True,
                    )
                    return ""
            return ""

        # --- Gather per-agent info ---
        # Collect requirements per agent from work_nodes, and build
        # the full agent roster from config_map.  ALL non-MCP agents
        # participate in consensus regardless of whether they currently
        # have assigned requirements — consensus exists precisely to
        # (re-)distribute work.
        agent_reqs: dict[str, list[tuple[str, str]]] = {}

        for node in work_nodes:
            aids = (
                node.get("assigned_agent_ids")
                or node.get("agent_ids")
                or []
            )
            aid = aids[0] if aids else ""
            if not aid:
                continue
            req_text = node.get("requirement", "")
            if isinstance(req_text, dict):
                req_text = (
                    req_text.get("description")
                    or req_text.get("notes")
                    or str(req_text)
                )
            agent_reqs.setdefault(aid, []).append(
                (node.get("node_id", ""), req_text[:500])
            )

        # Build unique_agents from ALL non-MCP agents in config_map
        unique_agents: list[dict[str, str]] = []
        seen: set[str] = set()
        for aid, cfg in config_map.items():
            if "mcp" in aid or aid in seen:
                continue
            seen.add(aid)
            unique_agents.append({
                "agent_id": aid,
                "role": cfg.get("role", aid),
                "template": cfg.get("template", ""),
            })
            # Ensure every agent has an entry in agent_reqs
            agent_reqs.setdefault(aid, [])

        # P-G.5 方案 C (架构对称): single-agent rounds skip R1/R2/R3
        # (no peer to discuss with, no Manager synthesis needed, no
        # conflicts to resolve) but still run R4 so the plan dict —
        # including ``repos[].skills`` — is produced via the same
        # lookup_skills + submit_plan tool loop the multi-agent path
        # uses. Phase B.2-skills downstream therefore reads a single,
        # unified ``consensus_plans`` shape.
        is_single_agent = len(unique_agents) < 2
        if is_single_agent:
            # v106.1 F2: still write services.json so the lone agent has
            # a port contract.  Without it the agent falls back to
            # framework defaults which drift (vite 5173 -> 5186).
            try:
                self._write_single_agent_services_json(unique_agents)
            except Exception as exc:
                logger.warning(
                    "single-agent services.json write failed: %s", exc,
                )
            # Synthesise the bits of state R4 expects so we can fall
            # through into the existing Round 4 code path without
            # duplicating it. ``round1_results`` is consulted by R4's
            # _agent_plan to build the "其他 Agent 的讨论概要" — empty
            # list is the correct value when there is no peer.
            round1_results: list[tuple[str, str, str]] = []
            agent_responses = ""
            manager_data: dict = {}
            # ``consensus`` shape must mirror what R2 produces: a dict
            # with at least ``repos`` + ``api_contracts`` + ``shared_env``.
            # _auto_partition_repos derives the single-agent layout
            # deterministically from templates (one deployable repo per
            # template); _sanitize_repos_for_java fixes Java naming.
            _synth_repos = _auto_partition_repos(unique_agents)
            if _synth_repos:
                _synth_repos = _sanitize_repos_for_java(_synth_repos)
            consensus = {
                "repos": _synth_repos,
                "api_contracts": [],
                "shared_env": {},
                "required_flows": [],
            }
            logger.info(
                "[P-G.5 C] single-agent round: synthesised consensus "
                "with %d repo(s), skipping R1/R2/R3",
                len(_synth_repos),
            )

        # ── Round 1: Open discussion ──────────────────────────────
        self.sse.on_progress(
            phase="consensus_r1",
            message="团队圆桌讨论 (Round 1: 开放讨论)...",
        )

        feedback_section = ""
        if acceptance_feedback:
            fb_text = "\n".join(f"- {f}" for f in acceptance_feedback)
            feedback_section = (
                "\n\n## 上一轮验收反馈（针对这些问题讨论修复策略）\n\n"
                f"{fb_text}\n"
            )

        # v103 #2: inject previously-locked stack (if any) as a hard
        # constraint.  Empty string on R1 (no lock yet); populated on
        # R2+ once R1 Consensus wrote tech_stack.lock.  Prepended so
        # the LLM sees the constraint BEFORE any other instructions.
        try:
            _stack_lock_msg = _compose_stack_lock_prompt(
                self._shared_dir,
            )
        except Exception:
            _stack_lock_msg = ""
        if _stack_lock_msg:
            logger.info(
                "[Consensus] Tech stack lock injected: %s",
                _stack_lock_msg.split("\n")[0],
            )

        # v112 #9: 包名 ASCII 硬约束（防 com.loan超市 这类 unicode 致死错）
        # v98 观察到 Java 包名含中文 → mvn compile 必死；Node
        # package.json.name 也不接受大写/中文。在 consensus R1 就让
        # agents 看到这条约束，从技术选型阶段避开。
        _ascii_pkg_rule = (
            "\n\n# 【包名字符约束 v112】（ASCII only 硬约束）\n\n"
            "- Java package 路径：仅允许 `[a-z0-9_.]` "
            "（全部小写 ASCII，不允许中文/unicode/空格/大写字母/连字符）\n"
            "- Node `package.json` 的 `name` 字段：仅允许 "
            "`[a-z0-9_-]`（lowercase ASCII，不允许中文/大写/空格）\n"
            "- 目录结构必须与包路径一致（例 `com.example.project` → "
            "`src/main/java/com/example/project/`）\n"
            "- 违反此规则视为不可构建 —— 你在讨论技术选型、"
            "目录结构、子任务时必须用合法 ASCII 包名，不要用中文/拼音翻译。\n"
        )

        # v113-C / v148-C: required_flows generation directive
        # R1 consensus 阶段就让 agents 从 requirements 推断 UX 关键交互流程，
        # 写入 project_spec.required_flows；orchestrator 后续把这批流程
        # 固化为 /workspace/shared/required-flows.json 供 UX 验收消费。
        #
        # v148-C 改进 (335 round 95c2cf8d RCA):
        #   旧 prompt 把 5 类预设 (login/search/detail/form_submit/
        #   network_check) 当模板,LLM 凑满 5 类即停,79 reqs 项目实际
        #   只生成 5-15 个 flow,覆盖率 < 20%。多语言/下载/外链/弹层等
        #   业务功能完全没 flow,UX validator 看到 flow 不够用就自由
        #   发挥,行为方差大 → 触发 v113-B reason=mixed 砍价 (factor=0.6)
        #   导致总分震荡。
        #   新 prompt 移除 5 类硬限定,要求按业务覆盖率 ≥ 60% UX-testable
        #   req,且 tool_sequence 必须用具体 selector (#id / button:has-text)
        #   避免通用 .primary 这种匹配不到的废选择器。
        _required_flows_rule = (
            "\n\n【UX 流程推断 (v148-C)】\n"
            "你需要从 requirements 推断该项目的**全部** UX 关键交互"
            "流程,输出到 project_spec.required_flows 字段(list of "
            "dict):每个流程 {id, description, tool_sequence, "
            "expected_network_calls, source_reqs}。\n\n"
            "## 覆盖率要求 (硬约束)\n"
            "- 对于每条 UX-testable 的 requirement 至少推 1 个对应 "
            "flow。判断标准: 该 req 描述的功能能用浏览器交互验证 "
            "(点击/输入/导航/查看 DOM)。\n"
            "- 总 flow 数 = round(UX-testable req 数 × 0.6) 起步,"
            "**禁止只给 5-10 个通用 flow**。79 个 req 的项目至少给 "
            "20-30 个 flow。\n\n"
            "## 推荐覆盖维度 (不限于此)\n"
            "- 页面访问: 每个独立路由 1 个 navigate flow\n"
            "- 列表筛选: 每个 filter/Tab/状态切换 1 个 flow\n"
            "- CRUD: create/read/update/delete 各 1 个 flow,带网络断言\n"
            "- 弹层/Modal: open/close/确认/取消 各 1 个 flow\n"
            "- 多语言切换 (如有 i18n)\n"
            "- 下载/上传: trigger + 验证文件/Header\n"
            "- 外链跳转 (WhatsApp/邮件/电话 deep link)\n"
            "- 表单校验: 错误状态 + 边界值\n"
            "- 数据展示: 排行榜/统计/图表加载验证\n"
            "- 后台管理 (如适用): 各 entity 的 list/create/edit\n\n"
            "## tool_sequence 规则\n"
            "- 用 MCP playwright 工具名: browser_navigate / "
            "browser_click / browser_fill_form / browser_network_requests "
            "/ browser_take_screenshot / browser_console_messages / "
            "browser_select_option / browser_press_key\n"
            "- selector 必须**具体**: #id / button:has-text(\"创建\") / "
            "[data-testid=\"submit\"]。**禁用** button.primary / "
            ".card 这种通用 class — 它们容易在 fix round 改动后失效。\n"
            "- expected_network_calls 列出该 flow 应触发的 API: "
            "['POST /api/tasks', 'GET /api/tasks?status=todo']。\n"
            "- source_reqs 列出该 flow 覆盖的 req-id 列表 (如 "
            "['req-1553.a', 'req-1553.b'])。\n\n"
            "## 不输出的情况\n"
            "- 该 req 是纯后端逻辑/CDN 配置/防刷算法等无 UX 表现的,"
            "不要硬编 flow,在 source_reqs 不出现即可。\n"
            "- 第三方集成 (GA4/Sentry) 验证不需要 flow,只在 "
            "expected_network_calls 中包含其 endpoint。\n\n"
            "若输出空或格式错误,orchestrator 会 fallback 到 "
            "required-flows-default.json 通用 5 流程,但这会让 UX 验收"
            "覆盖度严重不足,直接拖累 acceptance UX 分数。\n"
        )

        async def _agent_round1(
            info: dict[str, str],
        ) -> tuple[str, str, str]:
            aid = info["agent_id"]
            role = info["role"]
            _agent_template = info.get("template", "")
            reqs = "\n".join(
                f"- [{nid}] {r}"
                for nid, r in agent_reqs.get(aid, [])
            )

            # Inject template's repo preference so the agent can
            # communicate it to the Manager during discussion.
            repo_hint = ""
            if _agent_template:
                from orchestration.agent_templates import (
                    get_repo_guidance,
                )
                _rg = get_repo_guidance(_agent_template)
                if _rg:
                    repo_hint = (
                        f"\n\n# 你的仓库偏好（基于你的职能模板 "
                        f"{_agent_template}）\n\n{_rg}\n"
                        "请在讨论仓库拆分时明确表达这个偏好。"
                    )

            prompt = (
                # v103 #2: stack lock MUST appear before any other
                # instructions so the LLM honors it when answering
                # "技术选型" below.
                _stack_lock_msg
                # v112 #9: ASCII 包名硬约束紧跟 stack lock，确保 LLM
                # 在讨论技术选型/目录结构/子任务时就避开 unicode 包名。
                + _ascii_pkg_rule
                # v113-C: required_flows 推断指令同步注入 R1 agent，
                # 让 agents 在表达技术选型意见时同时给出 UX 流程草案。
                + _required_flows_rule
                + f"# 项目需求\n\n{self.requirement[:2000]}\n\n"
                f"# 你负责的需求\n\n{reqs}\n\n"
                "# 运行环境\n\n"
                "容器内无预装数据库（可通过 apt/pip/npm 安装 SQLite），"
                "中国 VPC 网络，Node.js 22 + Python 3.12\n\n"
                "# 请讨论以下议题\n\n"
                "1. 仓库拆分：你的代码应该独立仓库还是和谁共享？\n"
                "2. 技术选型：你计划用什么技术栈？有什么约束？\n"
                "3. 目录结构：你的文件怎么组织？\n"
                "4. 接口需求：你需要其他 Agent 提供什么 API？"
                "你能提供什么 API？\n"
                "5. 端口和环境变量：你需要什么？\n"
                "6. 子任务分解：列出你计划实现的子任务"
                "（每个包含描述和涉及的文件路径）\n\n"
                "**注意**：如果需求中包含「管理系统/管理后台」，"
                "管理后台的 UI 页面由前端 Agent 负责实现，"
                "后端 Agent 只提供对应的 API 接口。\n\n"
                "请用中文简洁回答，每个议题 2-3 句话。"
                + repo_hint
                + feedback_section
            )
            system = (
                f"你是 {role}（模板：{_agent_template}），"
                "负责项目中你对应的需求部分。"
                "请从你的专业角度讨论团队协作议题。"
                if _agent_template else
                f"你是 {role}，负责项目中你对应的需求部分。"
                "请从你的专业角度讨论团队协作议题。"
            )
            text = await _call_llm(prompt, system=system)
            if text:
                self.sse.on_collaboration(
                    sender_agent_id=aid,
                    sender_role=role,
                    msg_type="consensus_round1",
                    content=text[:500],
                )
                await self._publish_consensus_collab(
                    phase="consensus_r1",
                    msg_type="consensus_round1",
                    round_index=1,
                    sender_agent_id=aid,
                    sender_role=role,
                    content=text,
                )
            return aid, role, text

        # Round 1 with retry — LLM calls may fail transiently (429,
        # timeout, etc.).  Retry up to 2 times before giving up.
        #
        # P-G.5 方案 C: single-agent path already initialised
        # ``round1_results = []`` and ``agent_responses = ""`` above;
        # skip the LLM call entirely (there is no peer to discuss
        # with) and let the rest of the function fall through to R4.
        if not is_single_agent:
            agent_responses = ""
            for _r1_attempt in range(3):
                round1_results = await asyncio.gather(
                    *[_agent_round1(info) for info in unique_agents],
                )
                agent_responses = "\n\n".join(
                    f"### {role} ({aid})\n{text}"
                    for aid, role, text in round1_results if text
                )
                if agent_responses:
                    break
                logger.warning(
                    "Consensus Round 1: all agents empty "
                    "(attempt %d/3), retrying in 3s...",
                    _r1_attempt + 1,
                )
                await asyncio.sleep(3)

            if not agent_responses:
                logger.warning("Consensus: all agents returned empty after 3 attempts, skipping")
                return None, None

        # ── Tool schemas for Manager function calling ─────────────
        # Build agent ID enum so the LLM can only pick from real IDs.
        _agent_id_enum = [ua["agent_id"] for ua in unique_agents]
        _agent_id_desc = ", ".join(
            f"{ua['agent_id']} ({ua['role']})" for ua in unique_agents
        )
        _consensus_tool = {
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
                    "questions": {"type": "object"},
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
                                                "enum": _agent_id_enum,
                                            },
                                            "description": (
                                                "负责该仓库的 Agent ID 列表。"
                                                "只能从以下 ID 中选择: "
                                                + _agent_id_desc
                                                + "。每个仓库至少一个 Agent。"
                                            ),
                                        },
                                        "scaffold_agent": {
                                            "type": "string",
                                            "enum": _agent_id_enum,
                                            "description": (
                                                "负责项目初始化（骨架搭建）"
                                                "的 Agent ID。"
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
                            # v149-D — declare required_flows as a tool_use
                            # field so LLM actually emits them. Earlier
                            # the prompt asked for required_flows but the
                            # schema didn't allow it, so Anthropic SDK
                            # tool_use silently dropped that key, every
                            # round fell back to required-flows-default.json
                            # (5 generic flows for 79-req projects).
                            "required_flows": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "id": {"type": "string"},
                                        "description": {"type": "string"},
                                        "tool_sequence": {
                                            "type": "array",
                                            "items": {"type": "string"},
                                        },
                                        "expected_network_calls": {
                                            "type": "array",
                                            "items": {"type": "string"},
                                        },
                                        "source_reqs": {
                                            "type": "array",
                                            "items": {"type": "string"},
                                        },
                                    },
                                    "required": ["id", "description", "tool_sequence"],
                                },
                                "description": (
                                    "UX 关键交互流程列表(覆盖率 ≥ 60% "
                                    "UX-testable req)。每个流程 {id, "
                                    "description, tool_sequence, "
                                    "expected_network_calls, source_reqs}。"
                                    "tool_sequence 用具体 Playwright 工具名 "
                                    "+ 具体 selector(#id / "
                                    "button:has-text)。79-req 项目应给 "
                                    "20-30 个 flow,不是 5-10 个。"
                                ),
                            },
                            "shared_env": {"type": "object"},
                        },
                    },
                },
                "required": ["has_conflicts"],
            },
        }

        async def _call_manager_tool(prompt: str) -> dict | None:
            """Call Manager LLM with tool_use (auto) and 429 retry.

            Uses ``tool_choice=auto`` because DashScope does not
            support ``tool_choice=tool`` with thinking-enabled models.
            Only one tool is provided so the model naturally calls it.
            """
            max_retries = 3
            messages = [{"role": "user", "content": prompt}]
            for attempt in range(max_retries):
                try:
                    resp = await asyncio.wait_for(
                        client.messages.create(
                            model=model,
                            max_tokens=4096,
                            system=(
                                "你是项目经理，负责综合各 Agent 的观点"
                                "并解决分歧。你**必须**调用 "
                                "submit_consensus 工具来输出结果。"
                                "**禁止**用纯文字回答，只能通过工具"
                                "调用来提交。"
                            ),
                            tools=[_consensus_tool],
                            tool_choice={"type": "auto"},
                            messages=messages,
                        ),
                        timeout=180,
                    )
                    for block in resp.content:
                        if block.type == "tool_use":
                            data = block.input
                            if isinstance(data, str):
                                data = json.loads(data)
                            return _unwrap_tool_input(data)
                    # LLM replied with text instead of tool call.
                    # Append its response + a reminder, then retry.
                    text_reply = "".join(
                        b.text for b in resp.content
                        if b.type == "text"
                    )
                    logger.warning(
                        "Consensus manager: no tool call on "
                        "attempt %d, retrying with reminder",
                        attempt + 1,
                    )
                    messages.append({
                        "role": "assistant",
                        "content": text_reply[:2000],
                    })
                    messages.append({
                        "role": "user",
                        "content": (
                            "你没有调用 submit_consensus 工具。"
                            "请不要用文字回答，必须调用 "
                            "submit_consensus 工具来提交你的结论。"
                        ),
                    })
                    continue
                except asyncio.TimeoutError:
                    if attempt < max_retries - 1:
                        logger.warning(
                            "Consensus manager: timeout on attempt "
                            "%d/%d, retrying", attempt + 1, max_retries,
                        )
                        continue
                    logger.warning(
                        "Consensus manager: timeout after %d attempts",
                        max_retries,
                    )
                    return None
                except Exception as exc:
                    if "429" in str(exc) and attempt < max_retries - 1:
                        wait = 2 ** attempt + 1
                        logger.info(
                            "Consensus manager: 429, retry in %ds "
                            "(%d/%d)", wait, attempt + 1, max_retries,
                        )
                        await asyncio.sleep(wait)
                        continue
                    logger.warning(
                        "Consensus manager tool call failed: %r",
                        exc, exc_info=True,
                    )
                    return None
            return None

        # ── Round 2: Manager synthesis ────────────────────────────
        self.sse.on_progress(
            phase="consensus_r2",
            message="团队圆桌讨论 (Round 2: Manager 综合分歧)...",
        )

        # v108 T7: serialize collaborative action items from previous
        # round into the Manager prompt so it can plan leader/follower
        # decomposition.  Fresh R1 (no acceptance_feedback) has no
        # collaborative items — this block is a no-op there.
        _collab_section = ""
        try:
            _prev_accept = (
                self.config.get("_prev_acceptance_map") or {}
            )
            _prev_action_items = _prev_accept.get("action_items") or {}
            _collab_items = []
            if isinstance(_prev_action_items, dict):
                _collab_items = (
                    _prev_action_items.get("collaborative") or []
                )
            if _collab_items:
                _collab_json = json.dumps(
                    _collab_items[:20],  # cap to keep prompt lean
                    ensure_ascii=False,
                    indent=2,
                )
                _collab_section = (
                    "\n\n# 上一轮 collaborative action items "
                    "(跨 agent，需 leader/follower 分解)\n\n"
                    f"```json\n{_collab_json}\n```\n"
                    + _MANAGER_R2_COLLABORATIVE_INSTRUCTION
                )
        except Exception:
            logger.debug(
                "Failed to serialize collaborative items for R2 prompt",
                exc_info=True,
            )

        # Derive repo constraints from agent templates
        _templates = {a["template"] for a in unique_agents if a.get("template")}
        _deployable_cats = sorted(_templates & _DEPLOYABLE_TEMPLATES)
        _team_constraint = ""
        if len(_deployable_cats) >= 2:
            _cats_list = "、".join(_deployable_cats)
            _team_constraint = (
                "**团队结构约束（MUST）**：\n"
                f"- 团队中存在 {len(_deployable_cats)} 种独立部署模板"
                f"（{_cats_list}），每类是一个**独立部署单元**\n"
                f"- 必须分配到 **≥{len(_deployable_cats)} 个不同仓库**，"
                "每类一个，独立 framework/port/agents，"
                "并在 api_contracts 中定义仓库间调用约定\n"
                "- 禁止合并为单仓库或 fullstack 框架"
                "（不同类别 Agent 各自有独立的启动命令和端口）\n"
                "- 你的输出若 repos 数量 < "
                f"{len(_deployable_cats)}，将被自动拒绝并要求重新规划\n\n"
            )

        manager_prompt = (
            # v103 #2: stack lock first — Manager MUST keep Round 1's
            # framework choice across rounds (no Node→Java / react→vue3
            # flips).
            _stack_lock_msg
            # v112 #9 (review fix): ASCII 包名硬约束也注入 Manager 合成
            # prompt。Manager 在冲突解决时可能重写 repo name / Java 包
            # 路径，必须与 R1 agents 看到同样的约束避免绕过。
            + _ascii_pkg_rule
            # v113-C: required_flows 指令也注入 Manager 合成 prompt，
            # 让 Manager 在汇总 agent 意见时把 required_flows 合并进
            # project_spec（而不是 agent 各说各话后被丢弃）。
            + _required_flows_rule
            + f"# 项目需求\n\n{self.requirement[:1500]}\n\n"
            "# 各 Agent 的讨论发言\n\n"
            f"{agent_responses}\n\n"
            "# 你的任务\n\n"
            "1. 识别分歧点和不兼容的技术选型\n"
            "2. 针对每个分歧提出解决建议\n"
            "3. 如果没有分歧，直接输出共识\n\n"
            + _team_constraint +
            "**仓库拆分原则**：\n"
            "- **每个独立运行的服务 = 一个仓库**。"
            "能单独启动、有自己的端口和启动命令的就是一个服务\n"
            "- **库/包不是服务**，不要拆成独立仓库。"
            "容器内没有 npm registry / pip index，"
            "跨仓库 import 不可用。共享代码放在使用方仓库内\n"
            "- **同一技术栈的多个应用**（如 H5 + Admin）"
            "放同一仓库、用子目录区分（apps/h5/、apps/admin/），"
            "这样可以共享组件和配置\n"
            "- 多个 Agent 写同一个仓库的**同一层目录**会导致"
            "文件覆盖（如 package.json、config 互相覆盖）。"
            "如果无法避免同目录写入，必须拆成独立仓库\n"
            "- API 定义放在后端仓库中，前端通过 api_contracts "
            "知道接口规范\n"
            "- 不要把 API 拆成独立仓库——API 属于后端\n\n"
            "**技术栈约束**：\n"
            "- 容器是纯静态托管环境，**不支持 SSR**。"
            "前端必须是纯客户端 SPA（如 React+Vite、Vue+Vite）\n"
            "- **禁止 Next.js、Nuxt、Remix、Astro SSR 等服务端渲染框架**"
            "——它们需要 Node.js 服务端运行，与容器环境不兼容\n"
            "- 后端可用 Node.js、Python、Java、Go 等任意语言。"
            "容器预装 Node.js 和 Python；Java/Go/Rust 等需要 Agent "
            "在启动时自行安装工具链（apt install default-jdk maven 等），"
            "**必须确保 self-verify 阶段服务能成功启动并响应 curl**\n\n"
            # v112 review fix: 删除此处的 partial ASCII 规则（仅覆盖 repo
            # name），已由 prompt 顶部的 _ascii_pkg_rule 完整覆盖
            # (Java package + Node name + 目录结构一致性).
            "**Agent 分配原则**：\n"
            "- 每个 Agent 分配到与自己职责匹配的仓库\n"
            "- 不同部署单元的 Agent 分到不同仓库\n"
            "- 同一部署单元的多个 Agent 可以共享仓库\n"
            "- 跨仓库协作通过 api_contracts 定义\n\n"
            "**共享仓库协作原则**：\n"
            "- 同仓库多 Agent 时，必须指定 scaffold_agent"
            "（负责项目初始化的 Agent）\n"
            "- scaffold_agent 负责：创建项目骨架（包管理器配置、"
            "构建工具、目录结构、路由框架）\n"
            "- 其他 Agent 在执行计划中声明 blocking 依赖 "
            "scaffold_agent\n"
            "- 共享仓库的 Agent 应明确各自负责的目录范围，"
            "减少文件冲突\n\n"
            "**api_contracts 规则**：\n"
            "- 多仓库时，列出仓库间的 API 调用契约\n"
            "- 单仓库可省略\n\n"
            "**示例1**（各自独立仓库）：\n"
            "```json\n"
            '{"repos": [\n'
            '  {"name": "frontend", "framework": "React", '
            '"port": 3000, "agents": ["agent-A"]},\n'
            '  {"name": "backend", "framework": "Express", '
            '"port": 8000, "agents": ["agent-B"]}\n'
            '],\n'
            '"api_contracts": [\n'
            '  {"path": "/api/todos", "method": "GET", '
            '"provider": "backend", "consumer": "frontend"}\n'
            "]}\n"
            "```\n\n"
            "**示例2**（多 Agent 共享仓库 + scaffold_agent）：\n"
            "```json\n"
            '{"repos": [\n'
            '  {"name": "frontend", "framework": "React+Vite", '
            '"port": 3000, "agents": ["agent-A", "agent-C"], '
            '"scaffold_agent": "agent-A"},\n'
            '  {"name": "backend", "framework": "Express", '
            '"port": 8000, "agents": ["agent-B"]}\n'
            '],\n'
            '"api_contracts": [\n'
            '  {"path": "/api/todos", "method": "GET", '
            '"provider": "backend", "consumer": "frontend"}\n'
            "]}\n"
            "```\n"
            "示例2中 agent-C 共享 frontend 仓库，"
            "scaffold_agent 为 agent-A，"
            "agent-C 在执行计划中声明 blocking 依赖 agent-A。\n"
            "\n\n**关于 consensus.repos[].skills(可选字段)**\n"
            "- 此字段为该 repo 的 agent 指定额外要安装的 skill 名"
            "(kebab-case,如 django-orm-advanced)。\n"
            "- **默认省略此字段**;仅当用户需求中明确提到某项 SkillRelease "
            "注册的 skill 时填写。skill 名必须与 SkillRelease 表中"
            "注册名完全匹配。\n"
            "- 未在 SkillRelease 注册的名字会被记入 round 结果的 "
            "missing_skills,不会让 round 失败,但会浪费一次查询。\n"
            "- baked 镜像已含 ~30 个基线 skill;大多数项目无需追加。\n"
            # v108 T7: append collaborative-item instruction at end
            # (strongest attention in LLM prompt).  Empty string on
            # fresh R1 / when there are no collaborative items.
            + _collab_section
        )
        # P-G.5 方案 C: single-agent already initialised manager_data
        # and consensus above; skip the Manager LLM synthesis.
        if not is_single_agent:
            manager_data = await _call_manager_tool(manager_prompt)

            self.sse.on_collaboration(
                sender_agent_id="manager",
                sender_role="Manager",
                msg_type="consensus_manager",
                content=json.dumps(
                    manager_data, ensure_ascii=False,
                )[:500] if manager_data else "",
            )
            if manager_data:
                await self._publish_consensus_collab(
                    phase="consensus_r2",
                    msg_type="consensus_manager",
                    round_index=2,
                    sender_agent_id="manager",
                    sender_role="Manager",
                    content=json.dumps(
                        manager_data, ensure_ascii=False,
                    ),
                )

            if not manager_data:
                logger.warning(
                    "Consensus: manager tool call returned nothing, "
                    "skipping",
                )
                return None, None

        # ── Round 3 (if conflicts): focused resolution ────────────
        # P-G.5 方案 C: single-agent has manager_data = {} (no
        # has_conflicts key) so the existing guard naturally skips R3.
        if manager_data.get("has_conflicts"):
            self.sse.on_progress(
                phase="consensus_r3",
                message="团队圆桌讨论 (Round 3: 分歧解决)...",
            )

            questions = manager_data.get("questions", {})
            if not isinstance(questions, dict):
                questions = {}
            conflicts_raw = manager_data.get("conflicts", [])
            if not isinstance(conflicts_raw, list):
                conflicts_raw = []
            conflicts_text = json.dumps(
                conflicts_raw,
                ensure_ascii=False, indent=2,
            )

            async def _agent_round3(
                info: dict[str, str],
            ) -> tuple[str, str, str]:
                aid = info["agent_id"]
                role = info["role"]
                q = questions.get(role, questions.get(aid, ""))
                prompt = (
                    "# Manager 分歧分析\n\n"
                    f"```json\n{conflicts_text}\n```\n\n"
                )
                if q:
                    prompt += (
                        f"# Manager 向你提出的问题\n\n{q}\n\n"
                    )
                prompt += (
                    "请回应 Manager 的分析，表明你的立场"
                    "（同意/反对/修改）并说明理由。简洁回答。"
                )
                system = (
                    f"你是 {role}。Manager 已分析了团队讨论的分歧，"
                    "请回应并给出你的最终立场。"
                )
                text = await _call_llm(prompt, system=system)
                if text:
                    self.sse.on_collaboration(
                        sender_agent_id=aid,
                        sender_role=role,
                        msg_type="consensus_round3",
                        content=text[:500],
                    )
                    await self._publish_consensus_collab(
                        phase="consensus_r3",
                        msg_type="consensus_round3",
                        round_index=3,
                        sender_agent_id=aid,
                        sender_role=role,
                        content=text,
                    )
                return aid, role, text

            round3_results = await asyncio.gather(
                *[_agent_round3(info) for info in unique_agents],
            )

            round3_responses = "\n\n".join(
                f"### {role} ({aid})\n{text}"
                for aid, role, text in round3_results if text
            )

            # Manager final decision (also via tool_use)
            final_prompt = (
                "# 原始分歧\n\n"
                f"```json\n{conflicts_text}\n```\n\n"
                "# Agent 回应\n\n"
                f"{round3_responses}\n\n"
                "# 你的任务\n\n"
                "基于各方回应，做出最终决定。"
                "将 has_conflicts 设为 false 并填写 consensus。"
            )
            final_data = await _call_manager_tool(final_prompt)

            self.sse.on_collaboration(
                sender_agent_id="manager",
                sender_role="Manager",
                msg_type="consensus_final",
                content=json.dumps(
                    final_data, ensure_ascii=False,
                )[:500] if final_data else "",
            )
            if final_data:
                await self._publish_consensus_collab(
                    phase="consensus_r3_final",
                    msg_type="consensus_final",
                    round_index=3,
                    sender_agent_id="manager",
                    sender_role="Manager",
                    content=json.dumps(
                        final_data, ensure_ascii=False,
                    ),
                )

            consensus = None
            if final_data:
                consensus = final_data.get("consensus")
                # LLM may return consensus as JSON string
                if isinstance(consensus, str):
                    try:
                        consensus = json.loads(consensus)
                    except (json.JSONDecodeError, TypeError):
                        consensus = None
                if not isinstance(consensus, dict) or not consensus.get("repos"):
                    # Model may put repos at top level
                    if final_data.get("repos"):
                        consensus = {
                            k: v for k, v in final_data.items()
                            if k not in (
                                "has_conflicts", "conflicts",
                                "questions",
                            )
                        }
                        logger.info(
                            "Consensus: extracted from final_data "
                            "top-level keys",
                        )
        elif not is_single_agent:
            # P-G.5 方案 C: single-agent already initialised consensus
            # from _auto_partition_repos; do not overwrite from a
            # synthetic empty manager_data here.
            consensus = manager_data.get("consensus")
            # LLM may return consensus as JSON string
            if isinstance(consensus, str):
                try:
                    consensus = json.loads(consensus)
                except (json.JSONDecodeError, TypeError):
                    consensus = None

            self.sse.on_collaboration(
                sender_agent_id="manager",
                sender_role="Manager",
                msg_type="consensus_final",
                content=json.dumps(
                    consensus, ensure_ascii=False,
                )[:500] if consensus else "",
            )
            if consensus:
                await self._publish_consensus_collab(
                    phase="consensus_r3_final",
                    msg_type="consensus_final",
                    round_index=3,
                    sender_agent_id="manager",
                    sender_role="Manager",
                    content=json.dumps(
                        consensus, ensure_ascii=False,
                    ),
                )

        # ── Unified null-consensus retry ──────────────────────────
        # Both has_conflicts paths converge here.  If consensus is
        # still None/empty, retry once with explicit instruction.
        # P-G.5 方案 C: skip the retry for single-agent — the
        # synthesised consensus is authoritative.
        if (
            not is_single_agent
            and (
                not consensus
                or not isinstance(consensus, dict)
                or not consensus.get("repos")
            )
        ):
            logger.info(
                "Consensus: null/empty consensus after Round %s, "
                "retrying with explicit instruction",
                "3 (conflicts resolved)" if manager_data.get("has_conflicts") else "2",
            )
            retry_prompt = (
                f"# 项目需求\n\n{self.requirement[:1500]}\n\n"
                "# 各 Agent 的讨论发言\n\n"
                f"{agent_responses}\n\n"
                "# 你的任务\n\n"
                "你之前没有填写 consensus 内容。"
                "请重新调用 submit_consensus，"
                "将 has_conflicts 设为 false，并在 consensus "
                "字段中填写完整的 repos 和 api_contracts。\n\n"
                "**重要**：repos 不能为空，根据项目需要合理拆分仓库。"
                "如果有多个仓库，api_contracts 必须列出仓库间的 API 调用。"
            )
            retry_data = await _call_manager_tool(retry_prompt)
            if retry_data:
                consensus = retry_data.get("consensus")
                if isinstance(consensus, str):
                    try:
                        consensus = json.loads(consensus)
                    except (json.JSONDecodeError, TypeError):
                        consensus = None
                # Try top-level repos
                if not consensus and retry_data.get("repos"):
                    consensus = _extract_top_level(retry_data)

        # ── Multi-layer fallback for consensus extraction ────────
        def _has_repos(d: dict | None) -> bool:
            if not d or not isinstance(d, dict):
                return False
            return bool(d.get("repos"))

        def _extract_top_level(d: dict) -> dict:
            return {
                k: v for k, v in d.items()
                if k not in (
                    "has_conflicts", "conflicts", "questions",
                )
            }

        # P-G.5 方案 C: single-agent has a synthesised consensus dict
        # which may carry empty ``repos`` (e.g. no deployable template);
        # skip the multi-layer fallback that would clobber it.
        if not is_single_agent and not _has_repos(consensus):
            # Try: manager_data.consensus (Round 2 may have it)
            r2_consensus = manager_data.get("consensus") if manager_data else None
            if _has_repos(r2_consensus):
                consensus = r2_consensus
                logger.info(
                    "Consensus: fell back to Round 2 consensus",
                )
            # Try: repos at top level of manager_data
            elif manager_data and manager_data.get("repos"):
                consensus = _extract_top_level(manager_data)
                logger.info(
                    "Consensus: extracted from manager_data "
                    "top-level keys",
                )

        if not is_single_agent and (
            not consensus or not isinstance(consensus, dict)
        ):
            logger.warning(
                "Consensus: no final consensus produced. "
                "manager_data keys: %s, consensus type: %s",
                list(manager_data.keys()) if manager_data else "None",
                type(consensus).__name__ if consensus else "None",
            )
            return None, None

        # ── Validate repo-agent mapping ─────────────────────────
        # Ensure every agent's role matches at least one repo's
        # agents list.  If not, retry with actual agent IDs so the
        # LLM uses the correct identifiers.
        repos_list = consensus.get("repos", [])
        if repos_list and len(repos_list) > 1:
            all_repo_agents: set[str] = set()
            for rdef in repos_list:
                for a in rdef.get("agents", []):
                    all_repo_agents.add(a)

            unmatched: list[dict[str, str]] = []
            for ua in unique_agents:
                aid = ua["agent_id"]
                role = ua["role"]
                matched = any(
                    role in rdef.get("agents", [])
                    or aid in rdef.get("agents", [])
                    for rdef in repos_list
                )
                if not matched:
                    unmatched.append({"agent_id": aid, "role": role})

            if unmatched:
                unmatched_desc = ", ".join(
                    f"{u['role']} (ID: {u['agent_id']})"
                    for u in unmatched
                )
                agent_id_list = ", ".join(
                    f"{ua['role']} (ID: {ua['agent_id']})"
                    for ua in unique_agents
                )
                logger.warning(
                    "Consensus: %d agent(s) not assigned to any "
                    "repo: %s. Repo agents: %s. Retrying...",
                    len(unmatched), unmatched_desc, all_repo_agents,
                )
                fix_prompt = (
                    f"# 项目需求\n\n{self.requirement[:1500]}\n\n"
                    "# 你之前的共识\n\n"
                    f"```json\n{json.dumps(consensus, ensure_ascii=False, indent=2)}\n```\n\n"
                    "# 错误\n\n"
                    f"以下 Agent 在 repos 的 agents 列表中找不到匹配：\n"
                    f"  未匹配: {unmatched_desc}\n\n"
                    "# 实际 Agent 列表（必须使用这些 ID）\n\n"
                    f"  {agent_id_list}\n\n"
                    "# 修复要求\n\n"
                    "repos 的 agents 数组中**必须使用上述 Agent ID**"
                    "（不是角色描述名），确保每个 Agent 至少出现在一个"
                    " repo 中。请重新调用 submit_consensus。"
                )
                fix_data = await _call_manager_tool(fix_prompt)
                if fix_data:
                    fix_consensus = fix_data.get("consensus")
                    if isinstance(fix_consensus, str):
                        try:
                            fix_consensus = json.loads(fix_consensus)
                        except (json.JSONDecodeError, TypeError):
                            fix_consensus = None
                    if not fix_consensus and fix_data.get("repos"):
                        fix_consensus = _extract_top_level(fix_data)
                    if fix_consensus and fix_consensus.get("repos"):
                        consensus = fix_consensus
                        logger.info(
                            "Consensus: repo-agent mapping fixed "
                            "after retry",
                        )

        # ── Programmatic repo partition (authoritative) ──────────
        # Code decides repo structure & agent assignment from templates.
        # Manager's framework choices are preserved via category match.
        # This replaces the previous structural-retry + mismatch-
        # correction logic — those were trying to fix LLM randomness
        # after the fact.  Now structure is deterministic.
        if consensus and isinstance(consensus, dict):
            auto_repos = _auto_partition_repos(unique_agents)
            if auto_repos:
                # v125: in fix rounds, the framework/port must come
                # from R1's original consensus (locked), not from the
                # fix-round LLM's reply.  Otherwise the LLM proposes
                # a different stack each round (FastAPI→Express→
                # FastAPI...) and auto_repos carries it over before
                # fix_strategy.json gets written — the later in-
                # memory lock at line ~11344 doesn't reach the file
                # that agents actually read.
                _is_fix_early = bool(
                    self.config.get("_incremental_round", False)
                )
                _orig_cfg = (
                    self.config.get("_original_consensus") or {}
                )
                _lock_source = (
                    _orig_cfg.get("repos")
                    if _is_fix_early else None
                )
                if _lock_source:
                    carry_repos = _lock_source
                    logger.info(
                        "[v125] Fix round: carrying framework/port "
                        "from R1 original consensus (%d repos)",
                        len(_lock_source),
                    )
                else:
                    carry_repos = consensus.get("repos", []) or []
                # Carry over framework/port from the source repo of
                # matching category (R1 lock on fix rounds; Manager's
                # own reply on the initial round).
                for auto_r in auto_repos:
                    auto_cat = _infer_repo_category(auto_r)
                    for m_r in carry_repos:
                        if not isinstance(m_r, dict):
                            continue
                        if _infer_repo_category(m_r) == auto_cat:
                            if m_r.get("framework"):
                                auto_r["framework"] = m_r["framework"]
                            if m_r.get("port"):
                                auto_r["port"] = m_r["port"]
                            break
                consensus["repos"] = auto_repos
                # v103 #6: sanitize Java repo names before they
                # leak into spec.json / agent plans / downstream
                if consensus.get("repos"):
                    consensus["repos"] = _sanitize_repos_for_java(
                        consensus["repos"],
                    )
                logger.info(
                    "Consensus: repos auto-partitioned: %s",
                    [
                        f"{r['name']}({r.get('framework','?')},"
                        f"port={r['port']},agents={len(r['agents'])})"
                        for r in auto_repos
                    ],
                )

        # ── Post-fix: ensure repos[].agents uses real agent IDs ────
        # The consensus LLM sometimes fills repos[].agents with role
        # descriptions ("backend-developer") instead of actual agent
        # IDs.  The retry prompt asks it to fix this, but results are
        # unreliable.  Instead of guessing, derive the correct mapping
        # from consensus_plans: each agent's plan was keyed by their
        # real agent_id, and its subtasks describe work for a specific
        # repo.  We match plan files/descriptions to repo names.
        # agent_plans_data is populated later in Round 4. At this point
        # it may not exist yet — only use it as fallback if available.
        repos_list = consensus.get("repos", []) if consensus else []
        _plans = locals().get("agent_plans_data") or {}
        if repos_list and _plans:
            real_aids = set(_plans.keys())
            all_repo_agents: set[str] = set()
            for rdef in repos_list:
                for a in rdef.get("agents", []):
                    all_repo_agents.add(a)

            # Check if any repo agent is NOT a real agent ID
            if not all_repo_agents.issubset(real_aids):
                logger.info(
                    "Consensus: repo agents %s don't match real IDs %s"
                    " — deriving from plans",
                    all_repo_agents, real_aids,
                )
                # Strategy: for each agent's plan, count which repo
                # name appears most in its subtask descriptions/files.
                repo_names = [r.get("name", "") for r in repos_list]
                aid_to_repo: dict[str, str] = {}
                for aid, plan in _plans.items():
                    subtasks = plan.get("subtasks", [])
                    files = plan.get("estimated_files", [])
                    # Concatenate all text for matching
                    text = " ".join(
                        st.get("description", "") for st in subtasks
                    ) + " " + " ".join(files)
                    text_lower = text.lower()
                    best_repo = ""
                    best_score = 0
                    for rname in repo_names:
                        score = text_lower.count(rname.lower())
                        if score > best_score:
                            best_score = score
                            best_repo = rname
                    if best_repo:
                        aid_to_repo[aid] = best_repo

                # Apply mapping
                if len(aid_to_repo) == len(real_aids):
                    for rdef in repos_list:
                        rname = rdef.get("name", "")
                        matched = [
                            a for a, r in aid_to_repo.items()
                            if r == rname
                        ]
                        if matched:
                            rdef["agents"] = matched
                    logger.info(
                        "Consensus: repo-agent mapping derived from "
                        "plans: %s",
                        {r.get("name"): r.get("agents") for r in repos_list},
                    )

        # ── Write outputs ─────────────────────────────────────────
        try:
            spec_name = (
                "fix_strategy.json"
                if acceptance_feedback
                else "project_spec.json"
            )
            spec_path = os.path.join(self._shared_dir, spec_name)
            with open(spec_path, "w", encoding="utf-8") as f:
                json.dump(consensus, f, ensure_ascii=False, indent=2)

            # In fix rounds, lock repos/contracts/services from the
            # best checkpoint.  Don't let LLM re-negotiate architecture.
            _is_fix = self.config.get("_incremental_round", False)
            if _is_fix:
                _orig = self.config.get("_original_consensus") or {}
                if _orig.get("repos"):
                    consensus["repos"] = _orig["repos"]
                    logger.info(
                        "Fix round: locked repos from original consensus "
                        "(%d repos)",
                        len(_orig["repos"]),
                    )
            contract_path = os.path.join(
                self._shared_dir, "contracts", "api_spec.json",
            )
            contracts = consensus.get("api_contracts", [])
            if _is_fix and os.path.exists(contract_path):
                try:
                    with open(contract_path, encoding="utf-8") as _f:
                        _locked = json.load(_f)
                    consensus["api_contracts"] = _locked
                    contracts = _locked if isinstance(_locked, list) else [_locked]
                    logger.info(
                        "Fix round: loaded locked contracts from disk "
                        "(%d entries), skipping write",
                        len(_locked) if isinstance(_locked, list) else 1,
                    )
                except Exception as _exc:
                    logger.warning(
                        "Fix round: failed to load locked contracts: %s",
                        _exc,
                    )
            else:
                if contracts:
                    with open(contract_path, "w", encoding="utf-8") as f:
                        json.dump(
                            contracts, f, ensure_ascii=False, indent=2,
                        )

            # ── services.json: authoritative port/URL config ──
            # Agents read this instead of inventing their own ports.
            svc_path = os.path.join(
                self._shared_dir, "services.json",
            )
            if _is_fix and os.path.exists(svc_path):
                logger.info(
                    "Fix round: preserving existing services.json",
                )
            else:
                repos = consensus.get("repos", [])
                # v106.1 F2 — when consensus did not produce a repos list
                # (single-repo / simple project), synthesise one from the
                # registered agent templates so services.json still gets
                # written.  Without this, agents have no port contract
                # and fall back to framework defaults which drift.
                if not repos and config_map:
                    synth: list[dict] = []
                    for aid, cfg in config_map.items():
                        tmpl = cfg.get("template", "") or cfg.get(
                            "deployable_template", "",
                        )
                        repo_name = _REPO_NAME_BY_TEMPLATE.get(
                            tmpl, "",
                        )
                        port = _DEFAULT_PORT_BY_TEMPLATE.get(tmpl, 0)
                        if not repo_name or not port:
                            continue
                        existing = next(
                            (r for r in synth if r["name"] == repo_name),
                            None,
                        )
                        if existing:
                            if aid and aid not in existing["agents"]:
                                existing["agents"].append(aid)
                        else:
                            synth.append({
                                "name": repo_name,
                                "framework": tmpl,
                                "port": port,
                                "agents": [aid] if aid else [],
                            })
                    if synth:
                        repos = synth
                        logger.info(
                            "v106.1 F2: synthesised %d repo(s) from "
                            "agent templates for services.json",
                            len(synth),
                        )
                if repos:
                    # v103 #6: ASCII-slug Java/Kotlin repo names so
                    # agents derive valid mvn package paths
                    repos = _sanitize_repos_for_java(repos)
                    svc_map = {}
                    for repo in repos:
                        name = repo.get("name", "")
                        if not name:
                            continue
                        svc_map[name] = {
                            "port": repo.get("port", 0),
                            "framework": repo.get("framework", ""),
                            "agents": repo.get("agents", []),
                        }
                    # v115-1a: force B3 port pattern (3000-3099) to avoid
                    # privileged-port bind failures (agent runs as node
                    # user, can't bind <1024)
                    _v115_normalize_service_ports(svc_map)
                    # Sync the normalized port back into repos so
                    # downstream consumers reading ``consensus['repos']``
                    # see the same port that services.json declares.
                    # 661 R5 实证: _pre_acceptance_check 读
                    # consensus['repos'][].port,没 sync 时拿到旧的 8000,
                    # PreCheck 反复报"backend 端口 8000 不可达"-但服务
                    # 实际跑在 svc_map 重写后的 3001 上。
                    for _repo in repos:
                        _name = _repo.get("name", "")
                        if _name in svc_map:
                            _repo["port"] = svc_map[_name]["port"]
                    services_data = {
                        "services": svc_map,
                        "api_contracts": consensus.get(
                            "api_contracts", [],
                        ),
                    }
                    with open(svc_path, "w", encoding="utf-8") as f:
                        json.dump(
                            services_data, f, ensure_ascii=False, indent=2,
                        )
                    logger.info(
                        "Consensus: wrote services.json (%d services)",
                        len(svc_map),
                    )
                    # v103 #2: persist the stack choice so R2+
                    # Consensus cannot flip-flop frameworks.  First
                    # round wins; later writes refresh timestamp only.
                    try:
                        _round_for_lock = (
                            getattr(self, "_current_round", None)
                            or self.config.get("_current_round")
                            or 1
                        )
                        _write_tech_stack_lock(
                            self._shared_dir, repos,
                            round_num=_round_for_lock,
                        )
                    except Exception as _e:
                        logger.warning(
                            "tech_stack.lock write failed: %s", _e,
                        )

            logger.info(
                "Consensus: wrote %s (%d repos, %d contracts)",
                spec_name,
                len(consensus.get("repos", [])),
                len(contracts),
            )
        except Exception as exc:
            logger.warning(
                "Consensus: failed to write spec files: %s", exc,
            )

        # P0-A: persist consensus decisions (R3 output) so the Manager
        # card stops showing "(暂无决策)". Failures are swallowed by the
        # helper — never block the R4 phase that follows.
        try:
            await self._publish_consensus_decisions(consensus)
        except Exception:
            logger.warning(
                "Failed to publish consensus decisions",
                exc_info=True,
            )

        # ── Round 4: Agent detailed plans (tool_use) ────────────
        self.sse.on_progress(
            phase="consensus_r4",
            message="团队圆桌讨论 (Round 4: 制定执行计划)...",
        )

        # P-G.5: tool schemas shared with single-agent path
        # (see ``_make_submit_plan_tool`` / ``_make_lookup_skills_tool``
        # near the top of this module).  Both paths exhibit the same
        # multi-turn loop: lookup_skills 0+ times, then submit_plan.
        _plan_tool = _make_submit_plan_tool()
        _lookup_skills_tool = _make_lookup_skills_tool()

        # Keep full api_contracts — they are the cross-agent
        # collaboration contract.  Only trim verbose fields.
        _consensus_for_prompt = {
            "repos": consensus.get("repos", []),
            "api_contracts": consensus.get("api_contracts", []),
            "shared_env": consensus.get("shared_env", {}),
        }
        consensus_json = json.dumps(
            _consensus_for_prompt, ensure_ascii=False, indent=2,
        )

        async def _call_agent_plan_tool(
            prompt: str, system: str, *, label: str = "",
        ) -> dict | None:
            """Call agent LLM with lookup_skills + submit_plan tools.

            Multi-turn loop (max 10 iterations, P-G.5 P5):
              - Each iteration the LLM may call lookup_skills (0+ times)
                or submit_plan (once, ends the loop).
              - lookup_skills tool calls are answered with catalog results
                and we continue the loop.
              - submit_plan tool call returns the validated dict (preserves
                schema-validation retry logic from before P-G.5).
            """
            MAX_ITERATIONS = 10
            schema_retries_left = 3
            messages: list[dict] = [
                {"role": "user", "content": prompt},
            ]
            logger.info(
                "[PlanCall] %s: prompt=%d chars, starting tool loop",
                label, len(prompt),
            )
            # [v118-A] dump prompt for hang forensics — preserve from
            # pre-P-G.5 behavior
            try:
                import os as _os, time as _time
                _dd = "/tmp/prompts"
                _os.makedirs(_dd, exist_ok=True)
                _safe = (label or "unlabeled").replace("/", "_")[:40]
                with open(
                    f"{_dd}/{_safe}_{int(_time.time())}.txt",
                    "w", encoding="utf-8",
                ) as _pf:
                    _pf.write(f"=== system ===\n{system}\n\n")
                    _pf.write(f"=== prompt ({len(prompt)} chars) ===\n")
                    _pf.write(prompt)
            except Exception as _dump_exc:  # noqa: BLE001
                logger.warning(
                    "[v118-A] prompt dump failed: %r", _dump_exc,
                )

            for iteration in range(MAX_ITERATIONS):
                try:
                    _t0 = asyncio.get_event_loop().time()
                    resp = await client.messages.create(
                        model=model,
                        max_tokens=8192,
                        system=system,
                        tools=[_lookup_skills_tool, _plan_tool],
                        tool_choice={"type": "auto"},
                        messages=messages,
                    )
                    _elapsed = asyncio.get_event_loop().time() - _t0
                    _usage = getattr(resp, "usage", None)
                    logger.info(
                        "[PlanCall] %s iter=%d: %.1fs, in=%s out=%s",
                        label, iteration, _elapsed,
                        getattr(_usage, "input_tokens", "?"),
                        getattr(_usage, "output_tokens", "?"),
                    )

                    # Collect all tool_use blocks in the assistant message.
                    tool_uses = [
                        b for b in resp.content if b.type == "tool_use"
                    ]
                    if not tool_uses:
                        logger.warning(
                            "[PlanCall] %s iter=%d: no tool_use, retrying",
                            label, iteration,
                        )
                        messages.append({
                            "role": "assistant", "content": list(resp.content),
                        })
                        messages.append({
                            "role": "user",
                            "content": (
                                "请使用 lookup_skills 工具查 catalog,"
                                "然后调用 submit_plan 提交执行计划。"
                            ),
                        })
                        continue

                    # Persist the assistant turn (with all tool calls).
                    messages.append({
                        "role": "assistant",
                        "content": list(resp.content),
                    })

                    # Process tool calls in order.
                    tool_results: list[dict] = []
                    submit_plan_data: dict | None = None
                    for block in tool_uses:
                        data = block.input
                        if isinstance(data, str):
                            data = json.loads(data)
                        if block.name == "lookup_skills":
                            try:
                                q = data.get("query", "") if isinstance(data, dict) else ""
                                items = _run_lookup_skills(
                                    api_client=self.api_client,
                                    query=str(q),
                                )
                                tool_results.append({
                                    "type": "tool_result",
                                    "tool_use_id": block.id,
                                    "content": json.dumps(
                                        {"count": len(items), "items": items},
                                        ensure_ascii=False,
                                    ),
                                })
                            except Exception as _exc:
                                logger.exception(
                                    "[PlanCall] %s lookup_skills failed: %r",
                                    label, _exc,
                                )
                                tool_results.append({
                                    "type": "tool_result",
                                    "tool_use_id": block.id,
                                    "content": json.dumps({"error": str(_exc)}),
                                    "is_error": True,
                                })
                        elif block.name == "submit_plan":
                            submit_plan_data = (
                                _unwrap_tool_input(data)
                                if isinstance(data, dict) else None
                            )
                        else:
                            logger.warning(
                                "[PlanCall] %s: unknown tool %r",
                                label, block.name,
                            )

                    # If lookup happened, send results and continue loop.
                    if tool_results and submit_plan_data is None:
                        messages.append({
                            "role": "user",
                            "content": tool_results,
                        })
                        continue

                    # If submit_plan called, validate and return.
                    if submit_plan_data is not None:
                        sts = submit_plan_data.get("subtasks")
                        valid = (
                            isinstance(sts, list)
                            and all(isinstance(s, dict) for s in sts)
                            and len(sts) > 0
                        )
                        if valid:
                            return submit_plan_data
                        # Schema-invalid: retry within iteration budget.
                        schema_retries_left -= 1
                        if schema_retries_left <= 0:
                            logger.error(
                                "[PlanCall] %s: schema-invalid submit_plan, "
                                "no retries left", label,
                            )
                            return None
                        # Anthropic API requires every tool_use to have a
                        # matching tool_result. Build a tool_result with
                        # is_error=True for the invalid submit_plan, AND
                        # include any lookup_skills tool_results collected
                        # earlier in this iteration (combined-call case).
                        submit_plan_block = next(
                            (b for b in tool_uses if b.name == "submit_plan"),
                            None,
                        )
                        if submit_plan_block is not None:
                            tool_results.append({
                                "type": "tool_result",
                                "tool_use_id": submit_plan_block.id,
                                "content": (
                                    "subtasks 必须是 list-of-dict 且非空。"
                                    "请重新调用 submit_plan,确保 subtasks "
                                    "是非空的对象数组。"
                                ),
                                "is_error": True,
                            })
                        messages.append({
                            "role": "user",
                            "content": tool_results,
                        })
                        continue

                except Exception as _outer:
                    err_str = repr(_outer)
                    logger.exception(
                        "[PlanCall] %s iter=%d: LLM call failed: %s",
                        label, iteration, err_str,
                    )
                    # Retryable transient errors get exponential backoff.
                    # Match pre-P-G.5 semantics: 3-attempt exception budget
                    # (MAX_ITERATIONS=10 is the happy-path tool loop, not
                    # the exception retry budget).
                    is_retryable = (
                        '429' in err_str
                        or 'timeout' in err_str.lower()
                        or 'connection' in err_str.lower()
                    )
                    if is_retryable and iteration < 2:
                        backoff_s = 2 ** iteration + 1
                        logger.info(
                            "[PlanCall] %s: backoff %ds before retry",
                            label, backoff_s,
                        )
                        await asyncio.sleep(backoff_s)
                        continue
                    # Non-retryable or budget exhausted.
                    return None

            logger.warning(
                "[PlanCall] %s: max iterations (%d) reached without submit_plan",
                label, MAX_ITERATIONS,
            )
            return None

        # Pre-build all-requirements text for Round 4 prompt
        all_reqs_text = "\n".join(
            f"- [{nid}] {r}"
            for reqs_list in agent_reqs.values()
            for nid, r in reqs_list
        )
        # Dedupe (same req may appear under multiple agents)
        _seen_req_ids: set[str] = set()
        _deduped_lines: list[str] = []
        for reqs_list in agent_reqs.values():
            for nid, r in reqs_list:
                if nid not in _seen_req_ids:
                    _seen_req_ids.add(nid)
                    _deduped_lines.append(f"- [{nid}] {r}")
        all_reqs_text = "\n".join(_deduped_lines)

        async def _agent_plan(
            info: dict[str, str],
            mode: str = "",
        ) -> tuple[str, str, dict | None]:
            aid = info["agent_id"]
            role = info["role"]
            my_reqs = "\n".join(
                f"- [{nid}] {r}"
                for nid, r in agent_reqs.get(aid, [])
            )
            # [v118-B / v120-B] Delta prompt modes skip heavy sections
            # (consensus_json + others + all_reqs + 已有代码) to keep
            # prompt size small.  Workaround for DashScope server
            # silent-hang on specific re-plan payloads:
            #   - v117.3 #140 R2 orphan-rescue 71K × 3 → 67min hang
            #   - v119.0 #142 R2 fix-round consensus 85K × 3 → hang
            # orphan: empty R1 gap reqs.  fix: R2+ acceptance retry.
            _is_delta = mode in ("orphan", "fix")
            others = "" if _is_delta else "\n\n".join(
                f"### {r} ({a})\n{t[:600]}"
                for a, r, t in round1_results
                if a != aid and t
            )

            if mode == "orphan":
                prompt = (
                    "## 补充规划（Orphan Rescue）\n\n"
                    "上一轮有需求未被任何 agent 覆盖。"
                    "请基于之前的团队共识，"
                    "为你分配到的新增需求补充子任务到你的执行计划。\n\n"
                )
            elif mode == "fix":
                prompt = (
                    "## 修复规划（基于上一轮验收反馈）\n\n"
                    "上一轮验收存在未通过的需求。"
                    "请针对反馈内容修复问题，"
                    "在你的执行计划中补充或调整子任务。\n\n"
                )
            else:
                prompt = (
                    f"## 团队架构共识\n\n"
                    f"```json\n{consensus_json}\n```\n\n"
                    f"## 全部需求\n\n{all_reqs_text}\n\n"
                )
            if my_reqs:
                prompt += (
                    f"## 预分配给你的需求\n\n{my_reqs}\n\n"
                )
            if others:
                prompt += (
                    f"## 其他 Agent 的讨论概要\n\n{others}\n\n"
                )
            if acceptance_feedback:
                fb = "\n".join(f"- {f}" for f in acceptance_feedback)
                # Distinguish R4.5a reject from acceptance feedback
                _has_reject = any(
                    "计划审查驳回" in f for f in acceptance_feedback
                )
                _fb_title = (
                    "## 🚨 计划被驳回 — 必须修正以下问题\n\n"
                    if _has_reject
                    else "## 上一轮验收反馈\n\n"
                )
                prompt += (
                    f"{_fb_title}"
                    f"{fb}\n\n"
                    "**专注修复失败项。**\n\n"
                )
            # [v120-B] delta mode skips "已有代码" file list (can be
            # 20-40K chars). Agent can ls inside Claude Code runtime.
            if (
                not _is_delta
                and self.config.get("_incremental_round")
            ):
                fl = self._get_workspace_file_list()
                if fl:
                    prompt += (
                        "## 已有代码\n\n"
                        f"{fl}\n\n"
                    )
            # Build scaffold dependency hint from consensus
            _scaffold_hint = ""
            for _repo_def in consensus.get("repos", []):
                _sc = _repo_def.get("scaffold_agent")
                if _sc and _sc != aid and aid in _repo_def.get(
                    "agents", [],
                ):
                    _scaffold_hint = (
                        f"\n**注意**：你与 {_sc} 共享仓库 "
                        f"'{_repo_def.get('name')}'。"
                        f"{_sc} 是 scaffold_agent（负责项目骨架）。"
                        "你必须在 dependencies_on_others 中声明 "
                        f'blocking 依赖 {_sc}（{{"agent": "{_sc}", '
                        f'"what": "项目骨架就位", "blocking": true}}）。'
                        "你的第一个子任务应等待骨架就绪后再开始。\n"
                    )
                    break
                if _sc and _sc == aid:
                    _scaffold_hint = (
                        f"\n**注意**：你是仓库 "
                        f"'{_repo_def.get('name')}' 的 "
                        "scaffold_agent。你的前几个子任务必须优先完成"
                        "项目初始化（包管理器配置、构建工具、目录结构、"
                        "路由框架），让共享仓库的其他 Agent 尽早开始。\n"
                    )
                    break

            # Template-specific plan guidance
            _agent_cfg = config_map.get(aid, {})
            _agent_template = _agent_cfg.get("template", "")
            _template_guidance = ""
            logger.info(
                "[Plan] %s role=%s template=%s",
                aid[:20], role, _agent_template or "NONE",
            )
            if _agent_template:
                from orchestration.agent_templates import get_plan_guidance
                _tg = get_plan_guidance(_agent_template)
                if _tg:
                    _template_guidance = (
                        f"\n## 你的职能模板：{_agent_template}\n\n"
                        f"{_tg}\n"
                    )

            prompt += (
                "## 创建执行计划\n\n"
                "基于团队共识，使用 submit_plan 工具提交你的详细执行计划。\n"
                + _template_guidance +
                "规则：\n"
                "- 根据共识中你的角色和仓库，规划你应负责的需求\n"
                "- 预分配仅供参考，你应根据共识自主判断\n"
                "- 如果某个需求属于你的仓库但未预分配给你，也应规划\n"
                "- 跨仓库需求由各相关 Agent 各自规划己方部分\n"
                "- 具体列出文件路径\n"
                "- 每个子任务包含 parent_requirements（需求 ID 列表）\n"
                "- 声明对其他 Agent 的依赖（dependencies_on_others）\n"
                "- 如果你的子任务需要特殊 skill 才能完成"
                "（例如 django-orm-basics、playwright-e2e、"
                "tailwind-tokens），在该子任务里填写 suggested_skills "
                "字段（kebab-case 名称数组，可选）。注意：这只是建议；"
                "skills 安装需要用户审批后才可用，"
                "不要假定提交后立即生效。\n"
                + _scaffold_hint +
                "- **粒度约束**：\n"
                "  - 第一个子任务仅限：创建项目骨架"
                "（构建工具配置、目录结构、空入口文件）\n"
                "  - 禁止在第一个子任务中实现业务逻辑、"
                "创建模型、编写路由\n"
                "  - 每个子任务涉及的文件不超过 8 个。"
                "超过请拆成多个子任务\n"
                "  - 每个子任务应有明确的、可独立验证的交付物\n"
                "- 最后一个子任务必须是自验证：\n"
                "  (a) **第一步**：写 /workspace/shared/"
                "startup_{你的agent_id}.json\n"
                "  (b) 安装依赖 + 运行 build — "
                "**build 必须通过**，失败则修复代码重试\n"
                "  (c) 用 nohup 启动服务并 curl 健康端点：\n"
                "      `nohup node dist/server.js "
                "> /tmp/svc.log 2>&1 &`\n"
                "      `sleep 3 && curl -sf "
                "http://localhost:{port}/health`\n"
                "  (d) **端点完整性检查**：读取 "
                "`/workspace/shared/contracts/api_spec.json`（如存在），"
                "对你负责实现的每个端点跑 curl，返回 200/400/401 都算 OK，"
                "**返回 404 或 connection refused 必须修复**。"
                "前端则用 curl 访问 `/` 验证 HTML 返回含预期内容。\n"
                "  (e) curl 失败先查日志 "
                "`cat /tmp/svc.log`，不要盲目重启\n"
                "  build 未通过或端点 404 未修复不得标记完成。"
                "禁止写测试文件\n"
            )
            system_prompt = (
                f"你是 {role}。基于团队圆桌共识，"
                "创建你的执行计划。必须使用 submit_plan 工具。"
            )
            plan_data = await _call_agent_plan_tool(
                prompt, system=system_prompt, label=aid,
            )
            if plan_data:
                summary = json.dumps(
                    plan_data, ensure_ascii=False,
                )[:500]
                self.sse.on_collaboration(
                    sender_agent_id=aid,
                    sender_role=role,
                    msg_type="consensus_plan",
                    content=summary,
                )
                # Pair the SSE push with a persisted ingest so the
                # RoundTable timeline still shows this plan after a
                # page reload (transient SSE alone leaves the card
                # blank on refresh).
                await self._publish_consensus_collab(
                    phase="consensus_r4",
                    msg_type="consensus_plan",
                    round_index=4,
                    sender_agent_id=aid,
                    sender_role=role,
                    content=json.dumps(plan_data, ensure_ascii=False),
                )
            return aid, role, plan_data

        plan_results = await asyncio.gather(
            *[
                _agent_plan(info, mode="fix" if is_fix_round else "")
                for info in unique_agents
            ],
            return_exceptions=True,
        )

        agent_plans_data: dict[str, dict] = {}
        def _parse_plan_result(aid: str, role: str, plan_data: dict | None) -> bool:
            """Parse and clean plan_data into agent_plans_data. Returns True on success."""
            if not plan_data:
                logger.warning("[Consensus] %s (%s) plan DROPPED: returned None", aid, role)
                return False
            if not plan_data.get("subtasks"):
                logger.warning("[Consensus] %s (%s) plan DROPPED: empty subtasks. Keys: %s", aid, role, list(plan_data.keys()))
                return False
            _raw_subtasks = plan_data["subtasks"]
            if isinstance(_raw_subtasks, str):
                try:
                    _raw_subtasks = json.loads(_raw_subtasks)
                except (json.JSONDecodeError, TypeError):
                    try:
                        from json_repair import repair_json
                        _raw_subtasks = repair_json(_raw_subtasks, return_objects=True)
                        logger.info("[Consensus] %s: subtasks recovered via json_repair", aid)
                    except Exception:
                        logger.warning("[Consensus] %s (%s) plan DROPPED: subtasks is unparseable string (%d chars)", aid, role, len(plan_data["subtasks"]))
                        return False
                _item_types = [type(x).__name__ for x in (_raw_subtasks[:3] if isinstance(_raw_subtasks, list) else [_raw_subtasks])]
                logger.info("[Consensus] %s: subtasks was JSON string, parsed %d items (types: %s)", aid, len(_raw_subtasks) if isinstance(_raw_subtasks, list) else 1, _item_types)
            if not isinstance(_raw_subtasks, list):
                logger.warning("[Consensus] %s (%s) plan DROPPED: subtasks type=%s (expected list)", aid, role, type(_raw_subtasks).__name__)
                return False
            clean_subtasks = []
            for st in _raw_subtasks:
                if isinstance(st, str):
                    try:
                        st = json.loads(st)
                    except (json.JSONDecodeError, TypeError):
                        try:
                            from json_repair import repair_json
                            st = repair_json(st, return_objects=True)
                        except Exception:
                            continue
                if isinstance(st, dict):
                    clean_subtasks.append(st)
            plan_data["subtasks"] = clean_subtasks
            if not clean_subtasks:
                logger.warning("[Consensus] %s (%s) plan DROPPED: all %d subtasks failed cleaning", aid, role, len(_raw_subtasks))
                return False
            agent_plans_data[aid] = plan_data
            return True

        _dropped_agents: list[dict] = []
        for i, result in enumerate(plan_results):
            if isinstance(result, BaseException):
                _fail_aid = unique_agents[i]["agent_id"]
                _fail_role = unique_agents[i]["role"]
                logger.warning(
                    "[Consensus] %s (%s) plan DROPPED: "
                    "exception in _agent_plan: %s: %s",
                    _fail_aid, _fail_role,
                    type(result).__name__, str(result)[:300],
                )
                _dropped_agents.append(unique_agents[i])
                continue
            aid, role, plan_data = result
            if not _parse_plan_result(aid, role, plan_data):
                _dropped_agents.append(unique_agents[i])
                continue
            # Backfill estimated_files from subtask-level files if
            # the LLM truncated the top-level field (common with
            # 20+ subtasks — the JSON is so long that estimated_files
            # at the end gets cut off).
            if not plan_data.get("estimated_files"):
                all_files: set[str] = set()
                for st in plan_data["subtasks"]:
                    for f in st.get("files", []):
                        if isinstance(f, str):
                            all_files.add(f)
                plan_data["estimated_files"] = sorted(all_files)
            first_st = plan_data["subtasks"][0] if plan_data["subtasks"] else None
            if first_st:
                _first_files = first_st.get("files", [])
                if len(_first_files) > 10:
                    logger.warning(
                        "[Plan] %s first subtask has %d files (>10), "
                        "likely too coarse — init task may bleed",
                        aid, len(_first_files),
                    )
            logger.info(
                "[Consensus] %s (%s) plan: %d subtasks, %d files",
                aid, role,
                len(plan_data.get("subtasks", [])),
                len(plan_data.get("estimated_files", [])),
            )

        # ── Retry dropped plans (up to 1 retry) ────────────────
        if _dropped_agents:
            logger.info(
                "[Consensus] Retrying %d dropped plan(s): %s",
                len(_dropped_agents),
                [a["agent_id"] for a in _dropped_agents],
            )
            retry_results = await asyncio.gather(
                *[
                    _agent_plan(info, mode="fix" if is_fix_round else "")
                    for info in _dropped_agents
                ],
                return_exceptions=True,
            )
            for j, rresult in enumerate(retry_results):
                _ra = _dropped_agents[j]
                if isinstance(rresult, BaseException):
                    logger.warning(
                        "[Consensus] %s retry FAILED: %s",
                        _ra["agent_id"], str(rresult)[:200],
                    )
                    continue
                aid, role, plan_data = rresult
                if _parse_plan_result(aid, role, plan_data):
                    # Backfill estimated_files
                    if not plan_data.get("estimated_files"):
                        _all_f: set[str] = set()
                        for _st in plan_data["subtasks"]:
                            for _f in _st.get("files", []):
                                if isinstance(_f, str):
                                    _all_f.add(_f)
                        plan_data["estimated_files"] = sorted(_all_f)
                    logger.info(
                        "[Consensus] %s (%s) plan RECOVERED on retry:"
                        " %d subtasks",
                        aid, role,
                        len(plan_data.get("subtasks", [])),
                    )
                else:
                    logger.warning(
                        "[Consensus] %s retry still DROPPED", aid,
                    )

        # ── Round 4.5a: Fast reject ────────────────────────────
        # Quick sanity check: boundary violations, interface breaks,
        # tech stack swaps.  Runs on all rounds.
        # P-G.5 方案 C: single-agent has no peer to break contracts
        # with, and consensus["api_contracts"] is empty — skip the
        # cross-agent reject loop entirely. (The LLM check would only
        # waste tokens; the code-level boundary check also no-ops
        # because deployable_cats < 2 for a single template.)
        if agent_plans_data and not is_single_agent:
            # Step 1: Code-level boundary check (authoritative)
            _code_issues = _fast_reject_check(
                agent_plans_data, consensus, config_map,
            )

            # Step 2: LLM check for interface breaks + tech stack swaps
            _contracts_text = json.dumps(
                consensus.get("api_contracts", []),
                ensure_ascii=False,
            )
            _plans_summary = []
            for _aid, _plan in agent_plans_data.items():
                _role = config_map.get(_aid, {}).get("role", _aid)
                _lines = [f"### {_role}"]
                for _st in _plan.get("subtasks", []):
                    _f = ", ".join(_st.get("files", []))
                    _lines.append(
                        f"- {_st.get('id','?')}: "
                        f"{_st.get('description','')} [{_f}]"
                    )
                _plans_summary.append("\n".join(_lines))

            _passed = self.config.get("_passed_reqs", [])
            _reject_prompt = (
                f"## API 契约\n{_contracts_text}\n\n"
                f"## 已通过需求\n"
                f"{', '.join(_passed) if _passed else '(首轮)'}\n\n"
                f"## 各 Agent 修复计划\n\n"
                + "\n\n".join(_plans_summary) + "\n\n"
                "## 检查 2 类致命问题\n"
                "1. 接口破坏: 计划是否改变了 API 契约中的路径?\n"
                "2. 技术栈变更: 是否引入 consensus 中没有的框架?\n\n"
                '无致命问题输出 {"pass": true}\n'
                '有致命问题输出 {"pass": false, "fatal": ["问题"]}\n'
            )

            for _reject_attempt in range(3):
                _all_fatal = list(_code_issues)  # always include
                _reject_resp = await _call_llm(
                    _reject_prompt,
                    system=(
                        "你是代码审查员。只检查致命问题。"
                        "输出纯 JSON。"
                    ),
                )
                if '"pass": false' in _reject_resp.lower():
                    _all_fatal.append(_reject_resp[:500])

                if not _all_fatal:
                    logger.info("[Consensus R4.5a] Fast reject: PASS")
                    break

                logger.warning(
                    "[Consensus R4.5a] Reject round %d: "
                    "%d issue(s)",
                    _reject_attempt + 1, len(_all_fatal),
                )
                for _fi in _all_fatal:
                    logger.warning("  - %s", _fi[:200])

                if _reject_attempt >= 2:
                    logger.warning(
                        "[Consensus R4.5a] %d rounds failed — "
                        "invoking priority-based stack override "
                        "before proceeding",
                        _reject_attempt + 1,
                    )
                    # P0.3: Task 2 resolver — rewrite lower-priority
                    # agents' plans against the highest-priority
                    # agent's stack.
                    rewritten_plans, override_logs = (
                        _resolve_stack_conflict(
                            agent_plans_data,
                            list(config_map.values()),
                        )
                    )
                    for _lg in override_logs:
                        logger.warning(
                            "[Consensus R4.5a] %s", _lg,
                        )
                    agent_plans_data = rewritten_plans
                    if not override_logs:
                        logger.warning(
                            "[Consensus R4.5a] conflict not "
                            "resolvable by known STACK_MAPPING "
                            "entries; proceeding with ORIGINAL "
                            "plans (may need new mapping entry).",
                        )
                    break

                # Re-plan: extract readable text from LLM JSON
                _parsed_fatals = []
                for _fi in _all_fatal:
                    if '"fatal"' in str(_fi):
                        try:
                            _fj = json.loads(_fi) if isinstance(
                                _fi, str
                            ) else _fi
                            for _fm in _fj.get("fatal", []):
                                _parsed_fatals.append(_fm)
                        except (json.JSONDecodeError, TypeError):
                            _parsed_fatals.append(str(_fi)[:300])
                    else:
                        _parsed_fatals.append(str(_fi)[:300])

                _reject_feedback = (
                    "🚨 **计划审查驳回（第 "
                    f"{_reject_attempt + 1} 轮）**：\n"
                    + "\n".join(
                        f"- {f}" for f in _parsed_fatals
                    )
                    + "\n请根据以上问题修订你的 plan。"
                )
                # P0.2: before the 3rd (and final) re-plan attempt,
                # make the stack constraint impossible to miss.
                # _reject_attempt is 0-indexed, so >=1 means the
                # 2nd and 3rd re-plan prompts get the hard note.
                if _reject_attempt >= 1:
                    _stack_constraint_note = (
                        "\n\n⚠️ 技术栈强制约束（最后一次调整机会）：\n"
                        "你之前的 plan 使用了非 consensus 约定的技术栈。"
                        "请严格按照 consensus 的仓库技术栈重写，"
                        "**不要解释、不要反驳、不要部分采用**。"
                        "下一轮将由系统直接重写你的 plan。"
                    )
                    _reject_feedback = (
                        _reject_feedback + _stack_constraint_note
                    )
                _replan_infos = [
                    ua for ua in unique_agents
                    if ua["agent_id"] in agent_plans_data
                ]
                _saved_fb = acceptance_feedback
                if acceptance_feedback:
                    acceptance_feedback = list(acceptance_feedback) + [
                        _reject_feedback,
                    ]
                else:
                    acceptance_feedback = [_reject_feedback]

                _replan_results = await asyncio.gather(
                    *[
                        _agent_plan(
                            info,
                            mode="fix" if is_fix_round else "",
                        )
                        for info in _replan_infos
                    ],
                    return_exceptions=True,
                )
                acceptance_feedback = _saved_fb  # restore

                for _ri2, _rr2 in enumerate(_replan_results):
                    if isinstance(_rr2, BaseException):
                        continue
                    _aid2, _role2, _pd2 = _rr2
                    if _pd2 and _pd2.get("subtasks"):
                        agent_plans_data[_aid2] = _pd2
                        logger.info(
                            "[Consensus R4.5a] %s re-planned: "
                            "%d subtasks",
                            _aid2,
                            len(_pd2.get("subtasks", [])),
                        )
                _code_issues = _fast_reject_check(
                    agent_plans_data, consensus, config_map,
                )

        # ── Round 4.5b: Contracts auto-validation (code) ───────
        if agent_plans_data and consensus.get("api_contracts"):
            _contracts_validate(agent_plans_data, consensus)
            _warned = sum(
                1 for p in agent_plans_data.values()
                for st in p.get("subtasks", [])
                if isinstance(st, dict) and st.get("_contract_warnings")
            )
            if _warned:
                logger.info(
                    "[Consensus R4.5b] %d subtask(s) annotated "
                    "with contract warnings",
                    _warned,
                )

        # ── Local plan validation (no LLM) ──────────────────────
        if agent_plans_data:
            all_plan_files: dict[str, list[str]] = {}
            covered_reqs: set[str] = set()
            for aid, plan in agent_plans_data.items():
                for st in plan.get("subtasks", []):
                    for f in st.get("files", []):
                        # v112: bare filename → full path by owner repo
                        qf = self._qualify_file_path(aid, f)
                        all_plan_files.setdefault(qf, []).append(aid)
                    for pr in st.get("parent_requirements", []):
                        covered_reqs.add(pr)

            # C2: dedupe owners — same agent declaring writes in
            # multiple subtasks is self-overlap, not a cross-agent
            # conflict (don't trigger R5.5 renegotiation for it).
            file_conflicts: dict[str, list[str]] = {}
            self_overlap_files: list[str] = []
            for f, agents in all_plan_files.items():
                unique_owners = sorted(set(agents))
                if len(unique_owners) > 1:
                    file_conflicts[f] = unique_owners
                elif len(agents) > len(unique_owners):
                    self_overlap_files.append(f)
            if self_overlap_files:
                logger.info(
                    "Plan self-overlap (same agent across subtasks) "
                    "on %d file(s): %s",
                    len(self_overlap_files),
                    self_overlap_files[:5],
                )
            all_req_ids = {
                nid
                for reqs in agent_reqs.values()
                for nid, _ in reqs
            }
            missing_reqs = all_req_ids - covered_reqs

            notes: list[str] = []
            if file_conflicts:
                notes.append("文件冲突:")
                for f, agents in list(file_conflicts.items())[:10]:
                    notes.append(f"  - {f}: {', '.join(agents)}")
            if missing_reqs:
                notes.append(
                    f"未覆盖需求: {', '.join(missing_reqs)}"
                )
            if notes:
                logger.warning(
                    "Plan validation: %s", "; ".join(notes),
                )
                self.sse.on_collaboration(
                    sender_agent_id="manager",
                    sender_role="Manager",
                    msg_type="consensus_plan_review",
                    content="\n".join(notes),
                )
                await self._publish_consensus_collab(
                    phase="consensus_r4",
                    msg_type="consensus_plan_review",
                    round_index=4,
                    sender_agent_id="manager",
                    sender_role="Manager",
                    content="\n".join(notes),
                )

            # ── Round 5.5: Plan review (file conflict resolution) ──
            # When file conflicts exist and multiple agents are
            # involved, show each agent the full team plan and let
            # them self-correct overlaps.  This mirrors the Round 1→2
            # pattern (express → see global picture → adjust).
            if file_conflicts and len(agent_plans_data) > 1:
                logger.info(
                    "[Consensus R5.5] %d file conflict(s), "
                    "asking %d agent(s) to review full plan",
                    len(file_conflicts), len(agent_plans_data),
                )
                self.sse.on_progress(
                    phase="consensus_r5_5",
                    message="团队圆桌讨论 (Round 5.5: 分工确认)...",
                )

                # Build full team plan view
                team_plan_text = ""
                for _aid, _plan in agent_plans_data.items():
                    _cfg = config_map.get(_aid, {})
                    _role = _cfg.get("role", _aid)
                    team_plan_text += f"### {_role} ({_aid})\n"
                    for _st in _plan.get("subtasks", []):
                        _files = ", ".join(
                            _st.get("files", []),
                        ) or "(无文件)"
                        team_plan_text += (
                            f"- **{_st.get('id', '?')}**: "
                            f"{_st.get('description', '')[:80]}\n"
                            f"  文件: {_files}\n"
                        )
                    team_plan_text += "\n"

                # v105 P4.12: per-conflict cowrite vs split strategy.
                # Small files with natural concurrent edits shouldn't
                # force a single owner — agents can add their parts
                # side by side.  Large files or repeatedly-conflicted
                # ones still force split.
                _conflict_history = getattr(
                    self, "_r55_conflict_counts", {},
                )
                _repo_dir_for_strategy = (
                    getattr(self.workspace, "repo_dir", None) or "."
                )
                conflict_text = "以下文件被多个 Agent 计划修改：\n"
                for _f, _agents in list(file_conflicts.items())[:15]:
                    _names = [
                        config_map.get(a, {}).get("role", a)
                        for a in _agents
                    ]
                    _strategy = _decide_file_conflict_strategy(
                        _repo_dir_for_strategy,
                        _f,
                        _conflict_history.get(_f, 0),
                    )
                    if _strategy == "cowrite":
                        _hint = (
                            "(建议 cowrite: 各 Agent 添加自己的部分，"
                            "保留已有内容，无需单主人)"
                        )
                    else:
                        _hint = (
                            "(建议 split: Manager 决定单 owner — "
                            "文件较大或已重复冲突)"
                        )
                    conflict_text += (
                        f"- {_f}: {', '.join(_names)} {_hint}\n"
                    )

                _review_tool = {
                    "name": "submit_revised_plan",
                    "description": "审阅团队分工后提交调整后的计划",
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "changes_made": {
                                "type": "string",
                                "description": (
                                    "调整说明（无调整则写'无调整'）"
                                ),
                            },
                            "subtasks": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "id": {"type": "string"},
                                        "description": {
                                            "type": "string",
                                        },
                                        "parent_requirements": {
                                            "type": "array",
                                            "items": {"type": "string"},
                                        },
                                        "files": {
                                            "type": "array",
                                            "items": {"type": "string"},
                                        },
                                        "depends_on": {
                                            "type": "array",
                                            "items": {"type": "string"},
                                        },
                                    },
                                    "required": [
                                        "id", "description", "files",
                                    ],
                                },
                            },
                            "estimated_files": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                        },
                        "required": ["changes_made", "subtasks"],
                    },
                }

                async def _agent_review(
                    info: dict[str, str],
                ) -> tuple[str, str, dict | None]:
                    _aid = info["agent_id"]
                    _role = info["role"]
                    _cfg = config_map.get(_aid, {})
                    _tmpl = _cfg.get("template", "")

                    _tmpl_guidance = ""
                    if _tmpl:
                        from orchestration.agent_templates import (
                            get_plan_guidance,
                        )
                        _tg = get_plan_guidance(_tmpl)
                        if _tg:
                            _tmpl_guidance = (
                                f"\n## 你的职能模板：{_tmpl}\n\n"
                                f"{_tg}\n"
                            )

                    _prompt = (
                        f"## 团队架构共识\n\n"
                        f"```json\n{consensus_json}\n```\n\n"
                        f"## 团队完整分工\n\n{team_plan_text}"
                        f"## ⚠️ 文件冲突\n\n{conflict_text}\n"
                        + _tmpl_guidance
                        + "\n## 你的任务\n\n"
                        "审阅以上团队完整分工。如果你发现：\n"
                        "- 你计划修改的文件已经由负责该仓库的 "
                        "Agent 认领了\n"
                        "- 有文件冲突需要解决\n"
                        "- 你的分工有不合理的地方\n\n"
                        "请调整你的 plan 并用 "
                        "submit_revised_plan 工具提交。\n"
                        "如果无需调整，也要提交"
                        "（changes_made='无调整'）。\n"
                    )
                    _system = (
                        f"你是 {_role}。审阅团队完整分工后，"
                        "调整你的执行计划。"
                        "必须使用 submit_revised_plan 工具。"
                    )
                    # No asyncio.wait_for — R5.5 review is critical
                    # for file path normalization.  Retry on timeout
                    # and no-tool_use, same as _call_agent_plan_tool.
                    _messages: list[dict] = [
                        {"role": "user", "content": _prompt},
                    ]
                    for _attempt in range(3):
                        try:
                            resp = await client.messages.create(
                                model=model,
                                max_tokens=8192,
                                system=_system,
                                tools=[_review_tool],
                                tool_choice={"type": "auto"},
                                messages=_messages,
                            )
                            for block in resp.content:
                                if block.type == "tool_use":
                                    data = block.input
                                    if isinstance(data, str):
                                        data = json.loads(data)
                                    return _aid, _role, data
                            # No tool_use — retry with reminder
                            _txt = " ".join(
                                b.text for b in resp.content
                                if b.type == "text"
                            )
                            if _attempt < 2:
                                _messages.append({
                                    "role": "assistant",
                                    "content": _txt[:2000],
                                })
                                _messages.append({
                                    "role": "user",
                                    "content": (
                                        "你没有调用 submit_revised_plan "
                                        "工具。请必须调用它来提交。"
                                    ),
                                })
                                continue
                            return _aid, _role, None
                        except Exception as exc:
                            err_str = str(exc)
                            retryable = (
                                "429" in err_str
                                or "timeout" in err_str.lower()
                                or "TimeoutError" in type(exc).__name__
                            )
                            if retryable and _attempt < 2:
                                wait = 2 ** _attempt + 1
                                logger.warning(
                                    "Plan review [%s]: %s on attempt "
                                    "%d/3, retrying in %ds",
                                    _aid, type(exc).__name__,
                                    _attempt + 1, wait,
                                )
                                await asyncio.sleep(wait)
                                continue
                            logger.warning(
                                "Plan review failed for %s after %d "
                                "attempts: %r",
                                _aid, _attempt + 1, exc,
                            )
                            return _aid, _role, None
                    return _aid, _role, None

                review_results = await asyncio.gather(
                    *[
                        _agent_review(info)
                        for info in unique_agents
                        if info["agent_id"] in agent_plans_data
                    ],
                    return_exceptions=True,
                )

                # Apply revised plans
                revised_count = 0
                for _rv in review_results:
                    if isinstance(_rv, BaseException):
                        logger.warning(
                            "[Consensus R5.5] review exception: %s",
                            _rv,
                        )
                        continue
                    _aid, _role, _revised = _rv
                    if not _revised:
                        continue
                    changes = _revised.get("changes_made", "")
                    new_subtasks = _revised.get("subtasks", [])
                    if (
                        changes
                        and changes != "无调整"
                        and new_subtasks
                    ):
                        # Normalize subtasks
                        clean = []
                        for st in new_subtasks:
                            if isinstance(st, str):
                                try:
                                    st = json.loads(st)
                                except (json.JSONDecodeError, TypeError):
                                    continue
                            if isinstance(st, dict):
                                clean.append(st)
                        if clean:
                            agent_plans_data[_aid]["subtasks"] = clean
                            if _revised.get("estimated_files"):
                                agent_plans_data[_aid][
                                    "estimated_files"
                                ] = _revised["estimated_files"]
                            revised_count += 1
                            # v109 B: sync push permission to the
                            # agent's new file set so pre-receive
                            # won't REJECT the next push.
                            _grant_repos_for_plan(
                                self.workspace, _aid,
                                _revised.get("estimated_files") or [],
                            )
                            logger.info(
                                "[Consensus R5.5] %s revised: %s "
                                "(%d subtasks)",
                                _role, changes[:100],
                                len(clean),
                            )
                    else:
                        logger.info(
                            "[Consensus R5.5] %s: 无调整", _role,
                        )

                if revised_count:
                    logger.info(
                        "[Consensus R5.5] %d agent(s) revised plans",
                        revised_count,
                    )

                # C3: post-R5.5 check — recompute conflicts; if any
                # file still has multiple agents *without* subtask-level
                # depends_on chain (checked downstream in fine-dep
                # resolution), flag as hard unresolved. Don't fail the
                # whole round yet (that'd waste R1 work), but record
                # the violation so acceptance can penalize and the
                # next fix round can prioritize.
                _post_r55_files: dict[str, list[str]] = {}
                for _aid, _plan in agent_plans_data.items():
                    for _st in _plan.get("subtasks", []):
                        for _f in _st.get("files", []):
                            # v112 C3 fix: qualify post-R5.5 keys symmetric
                            # with pre-R5.5
                            _qf = self._qualify_file_path(_aid, _f)
                            _post_r55_files.setdefault(
                                _qf, [],
                            ).append(_aid)
                _post_conflicts = {
                    f: sorted(set(agents))
                    for f, agents in _post_r55_files.items()
                    if len(set(agents)) > 1
                }
                if _post_conflicts:
                    logger.warning(
                        "[Consensus R5.5] %d conflict(s) remain after "
                        "review: %s",
                        len(_post_conflicts),
                        list(_post_conflicts.items())[:3],
                    )
                    self.config["_post_r55_conflicts"] = _post_conflicts
                else:
                    self.config.pop("_post_r55_conflicts", None)

                # v112: hard arbitration — R5.5 review 后仍有冲突，按 repo owner 强制
                if _post_conflicts and self._repo_layout:
                    logger.warning(
                        "[v112] R5.5 hard arbitration / 硬仲裁: %d conflict(s) "
                        "still remain after review — assigning by repo owner",
                        len(_post_conflicts),
                    )
                    for f, contenders in list(_post_conflicts.items()):
                        repo_name = f.split("/", 1)[0] if "/" in f else None
                        owner_agents = (
                            self._repo_layout.get(repo_name, [])
                            if repo_name else []
                        )
                        if not owner_agents:
                            continue
                        winner = owner_agents[0]
                        logger.info(
                            "[v112] hard arbitration: %s winner=%s (repo=%s)",
                            f, winner, repo_name,
                        )
                        for aid in contenders:
                            if aid == winner:
                                continue
                            plan = agent_plans_data.get(aid, {})
                            for st in plan.get("subtasks", []):
                                st["files"] = [
                                    x for x in st.get("files", [])
                                    if self._qualify_file_path(aid, x) != f
                                ]
                        # Remove from conflict set now that ownership is resolved
                        _post_conflicts.pop(f, None)
                    # Update stored conflicts after arbitration
                    if _post_conflicts:
                        self.config["_post_r55_conflicts"] = _post_conflicts
                    else:
                        self.config.pop("_post_r55_conflicts", None)

                # v105 P4.12: record conflict history so next round's
                # _decide_file_conflict_strategy knows to force split
                # after ≥3 prior conflicts on the same file.
                if not hasattr(self, "_r55_conflict_counts"):
                    self._r55_conflict_counts = {}
                for _f in file_conflicts:
                    self._r55_conflict_counts[_f] = (
                        self._r55_conflict_counts.get(_f, 0) + 1
                    )

            # ── Orphan requirement rescue ─────────────────────────
            # If some requirements are not covered by any subtask,
            # distribute orphans to agents and re-run Round 4 planning
            # so each agent generates proper subtasks using the same
            # tool_use flow as the initial planning round.
            if missing_reqs and agent_plans_data:
                orphan_details: list[str] = []
                for nid in missing_reqs:
                    for reqs in agent_reqs.values():
                        for rid, rtxt in reqs:
                            if rid == nid:
                                orphan_details.append(
                                    f"- {rid}: {rtxt[:200]}"
                                )
                orphan_text = "\n".join(orphan_details)
                agent_summary = "\n".join(
                    f"- {aid} ({config_map.get(aid, {}).get('role', aid)})"
                    f": repos={config_map.get(aid, {}).get('repos', [])}"
                    for aid in agent_plans_data
                )
                logger.info(
                    "Orphan rescue: %d uncovered reqs, "
                    "asking manager to distribute then re-planning",
                    len(missing_reqs),
                )

                # Step 1: Manager distributes orphans to agents
                dist_prompt = (
                    "以下需求未被任何 Agent 的计划覆盖：\n"
                    + orphan_text
                    + "\n\n可用 Agent：\n" + agent_summary
                    + "\n\n每个需求可以分配给一个或多个 Agent"
                    "（如果需要多 Agent 协作）。\n"
                    "返回 JSON：\n"
                    '{"agent_id": ["req-id", ...], ...}\n'
                    "例如：\n"
                    '{"Agent-A": ["req-1", "req-2"], '
                    '"Agent-B": ["req-2", "req-3"]}'
                )
                try:
                    import re as _re

                    dist_raw = None
                    for _dist_attempt in range(3):
                        try:
                            dist_raw = await _call_llm(
                                dist_prompt,
                                system=(
                                    "你是项目经理。根据每个 Agent 的"
                                    "角色和仓库，将孤儿需求分配给最合适"
                                    "的 Agent。一个需求可以分配给多个 "
                                    "Agent（多对多）。"
                                ),
                            )
                            break
                        except Exception as _dist_exc:
                            if _dist_attempt < 2:
                                logger.warning(
                                    "Orphan rescue LLM attempt %d failed: "
                                    "%s, retrying...",
                                    _dist_attempt + 1, _dist_exc,
                                )
                                await asyncio.sleep(2 ** _dist_attempt + 1)
                            else:
                                raise
                    _json_match = _re.search(
                        r"\{[\s\S]*\}", dist_raw or "",
                    )
                    if not _json_match:
                        raise ValueError("No JSON in manager response")
                    distribution: dict[str, list[str]] = json.loads(
                        _json_match.group(),
                    )

                    # Step 2: Append orphan reqs to agent_reqs, then
                    # re-run _agent_plan for affected agents only.
                    orphan_req_map: dict[str, str] = {}
                    for nid in missing_reqs:
                        for reqs in agent_reqs.values():
                            for rid, rtxt in reqs:
                                if rid == nid:
                                    orphan_req_map[rid] = rtxt

                    affected_agents: set[str] = set()
                    _planless_agents: set[str] = set()
                    _all_agent_ids = {
                        ua["agent_id"] for ua in unique_agents
                    }
                    for aid, req_ids in distribution.items():
                        if aid not in _all_agent_ids:
                            continue
                        for rid in req_ids:
                            if rid in orphan_req_map:
                                agent_reqs.setdefault(aid, []).append(
                                    (rid, orphan_req_map[rid]),
                                )
                                affected_agents.add(aid)
                                if aid not in agent_plans_data:
                                    _planless_agents.add(aid)
                    if _planless_agents:
                        logger.info(
                            "Orphan rescue: %d agent(s) have no plan, "
                            "will create fresh plans: %s",
                            len(_planless_agents),
                            list(_planless_agents),
                        )

                    if affected_agents:
                        logger.info(
                            "Orphan rescue: re-planning %d agent(s) "
                            "with new reqs: %s",
                            len(affected_agents),
                            list(affected_agents),
                        )
                        # Re-run Round 4 planning for affected agents
                        replan_infos = [
                            ua for ua in unique_agents
                            if ua["agent_id"] in affected_agents
                        ]
                        replan_results = await asyncio.gather(
                            *[
                                _agent_plan(info, mode="orphan")
                                for info in replan_infos
                            ],
                            return_exceptions=True,
                        )
                        for _rp in replan_results:
                            if isinstance(_rp, BaseException):
                                logger.warning(
                                    "Orphan rescue exception: %s", _rp,
                                )
                                continue
                            aid, role, plan_data = _rp
                            if not plan_data:
                                continue
                            if aid in _planless_agents:
                                # Agent had no plan — use the full
                                # new plan directly.
                                agent_plans_data[aid] = plan_data
                                logger.info(
                                    "Orphan rescue: %s got fresh plan "
                                    "with %d subtask(s)",
                                    aid,
                                    len(plan_data.get("subtasks", [])),
                                )
                                continue
                            # Merge new subtasks into existing plan
                            existing = agent_plans_data.get(aid, {})
                            new_sts = plan_data.get("subtasks", [])
                            # v103 #5: LLM sometimes returns the
                            # subtasks field as a str — iterating it
                            # would go per-char.  Short-circuit once
                            # here instead of per-char in the loop
                            # body below.
                            if not isinstance(new_sts, list):
                                logger.warning(
                                    "Orphan rescue: plan_data."
                                    "subtasks is %s, skip (agent=%s)",
                                    type(new_sts).__name__, aid,
                                )
                                continue
                            existing_ids = {
                                st.get("id")
                                for st in existing.get("subtasks", [])
                            }
                            added = 0
                            for st in new_sts:
                                # E1: LLM sometimes returns bare strings
                                # in the subtasks array; skip non-dicts
                                # so .get() doesn't raise
                                # "'str' object has no attribute 'get'".
                                if not isinstance(st, dict):
                                    logger.warning(
                                        "Orphan rescue skip non-dict "
                                        "subtask entry: %r",
                                        str(st)[:120],
                                    )
                                    continue
                                # Only add subtasks covering orphan reqs
                                prs = set(
                                    st.get("parent_requirements", []),
                                )
                                if prs & missing_reqs:
                                    if st.get("id") not in existing_ids:
                                        existing.setdefault(
                                            "subtasks", [],
                                        ).append(st)
                                        added += 1
                            if added:
                                logger.info(
                                    "Orphan rescue: %s gained "
                                    "%d new subtask(s)",
                                    aid, added,
                                )
                except Exception as exc:
                    logger.warning(
                        "Orphan rescue failed: %s", exc,
                    )

        # v113-F: prototype gap filling
        try:
            _gaps = self._detect_prototype_gap(
                consensus if isinstance(consensus, dict) else {}
            )
            if _gaps:
                _target_aid = self._pick_prototype_supplement_agent(
                    list(config_map.values())
                    if isinstance(config_map, dict) else []
                )
                if _target_aid:
                    self._inject_supplement_subtasks(
                        agent_plans_data, _gaps, _target_aid,
                    )
        except Exception as _e:
            logger.warning(
                "[v113-F] gap filling failed: %s — continuing", _e,
            )

        # v108 T1 — inject integration-verify subtask as the last
        # step of every code agent plan.  Does so before R5 fine-dep
        # so the new subtask participates in the rest of the
        # orchestration lifecycle (dep declarations, board push, etc.)
        # and drift surfaces inside the agent's own subtask loop,
        # not at R1-end PreCheck.
        for _iv_aid, _iv_plan in list(agent_plans_data.items()):
            agent_plans_data[_iv_aid] = (
                _inject_integration_verify_subtask(_iv_plan, _iv_aid)
            )

        # ── Round 5: Fine-grained cross-agent dependencies ─────
        # Each agent sees ALL subtask plans and declares which
        # specific subtasks it needs to wait for.  This replaces
        # the coarse "wait for entire agent" dependency with
        # precise subtask-to-subtask edges.
        if len(agent_plans_data) >= 2:
            self.sse.on_progress(
                phase="consensus_r5",
                message="团队圆桌讨论 (Round 5: 声明细粒度依赖)...",
            )

            # Build a summary of ALL agents' subtasks
            all_plans_summary: list[str] = []
            for aid, plan in agent_plans_data.items():
                cfg = config_map.get(aid, {})
                role = cfg.get("role", aid)
                lines = [f"### {role} ({aid})"]
                for st in plan.get("subtasks", []):
                    st_id = st.get("id", "?")
                    st_desc = st.get("description", "")[:120]
                    st_files = ", ".join(st.get("files", [])[:5])
                    lines.append(
                        f"- **{st_id}**: {st_desc}"
                        + (f" [{st_files}]" if st_files else "")
                    )
                all_plans_summary.append("\n".join(lines))

            plans_text = "\n\n".join(all_plans_summary)

            _dep_tool = {
                "name": "declare_dependencies",
                "description": "声明你的 subtask 对其他 Agent subtask 的依赖",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "dependencies": {
                            "type": "array",
                            "description": "依赖列表",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "my_task": {
                                        "type": "string",
                                        "description": (
                                            "你的 subtask ID"
                                        ),
                                    },
                                    "depends_on": {
                                        "type": "string",
                                        "description": (
                                            "对方的 subtask ID，"
                                            "格式: agent_id/task_id"
                                        ),
                                    },
                                    "reason": {
                                        "type": "string",
                                        "description": "依赖原因",
                                    },
                                },
                                "required": [
                                    "my_task", "depends_on",
                                ],
                            },
                        },
                    },
                    "required": ["dependencies"],
                },
            }

            async def _agent_declare_deps(
                info: dict[str, str],
            ) -> tuple[str, dict | None]:
                aid = info["agent_id"]
                role = info["role"]
                my_plan = agent_plans_data.get(aid, {})
                my_subtasks = my_plan.get("subtasks", [])
                other_agents = [
                    oid for oid in agent_plans_data.keys() if oid != aid
                ]
                if _should_skip_fine_dep(my_subtasks, other_agents):
                    logger.info(
                        "Round 5: skipping fine-dep LLM for %s "
                        "(subtasks=%d, peers=%d)",
                        aid, len(my_subtasks), len(other_agents),
                    )
                    return aid, {"dependencies": []}

                my_lines = "\n".join(
                    f"- {st.get('id', '?')}: "
                    f"{st.get('description', '')[:100]}"
                    for st in my_subtasks
                )

                prompt = (
                    f"## 所有 Agent 的执行计划\n\n"
                    f"{plans_text}\n\n"
                    f"## 你的计划 ({role})\n\n{my_lines}\n\n"
                    "## 声明依赖\n\n"
                    "查看其他 Agent 的 subtask 列表，"
                    "声明你的哪些 subtask 需要等待哪个"
                    "其他 Agent 的 subtask 完成后才能开始。\n\n"
                    "规则：\n"
                    "- 只声明**真正需要等待**的依赖，"
                    "不要过度声明\n"
                    "- 如果你的工作完全独立（如后端 API "
                    "不依赖前端），可以声明空列表\n"
                    "- depends_on 格式: `agent_id/task_id`\n"
                    "- 如果没有任何依赖，返回空数组 []\n"
                )
                system = (
                    f"你是 {role}。根据所有 Agent 的计划，"
                    "声明你的细粒度 subtask 依赖。"
                    "使用 declare_dependencies 工具。"
                )

                from ._acceptance import _merge_tool_use_blocks

                max_retries = 3
                for attempt in range(max_retries):
                    try:
                        resp = await asyncio.wait_for(
                            client.messages.create(
                                model=model,
                                max_tokens=2048,
                                system=system,
                                tools=[_dep_tool],
                                tool_choice={"type": "auto"},
                                messages=[
                                    {"role": "user", "content": prompt},
                                ],
                            ),
                            timeout=60,
                        )
                        merged = _merge_tool_use_blocks(
                            list(resp.content),
                            "declare_dependencies",
                        )
                        if merged is not None:
                            return aid, _unwrap_tool_input(merged)
                        for block in resp.content:
                            if block.type == "tool_use":
                                data = block.input
                                if isinstance(data, str):
                                    data = json.loads(data)
                                return aid, _unwrap_tool_input(data)
                        logger.info(
                            "Round 5: %s returned no tool_use block "
                            "(treating as empty deps)", aid,
                        )
                        return aid, {"dependencies": []}
                    except Exception as exc:
                        if "429" in str(exc) and attempt < max_retries - 1:
                            await asyncio.sleep(2 ** attempt + 1)
                            continue
                        logger.warning(
                            "Round 5 dep call failed for %s: %s",
                            aid, _fine_dep_exception_summary(exc),
                        )
                        return aid, None
                return aid, None

            dep_results = await asyncio.gather(
                *[_agent_declare_deps(info) for info in unique_agents],
                return_exceptions=True,
            )

            # Merge fine-grained deps into agent plans
            for _dr in dep_results:
                if isinstance(_dr, BaseException):
                    logger.warning("[Consensus R5] dep exception: %s", _dr)
                    continue
                aid, dep_data = _dr
                if not dep_data:
                    continue
                deps = dep_data.get("dependencies", [])
                if not deps:
                    continue
                # Store as _fine_deps on the plan for
                # _expand_graph_with_subtasks to use
                if aid in agent_plans_data:
                    agent_plans_data[aid]["_fine_deps"] = deps
                    logger.info(
                        "[Consensus R5] %s declared %d fine deps",
                        aid, len(deps),
                    )
                    for d in deps[:5]:
                        logger.info(
                            "  %s → %s (%s)",
                            d.get("my_task", "?"),
                            d.get("depends_on", "?"),
                            d.get("reason", "")[:60],
                        )

            # ── Auto-inject file-level deps ───────────────────────
            # If multiple subtasks modify the same file, force them
            # to run sequentially (ordered by template priority:
            # code-backend → code-frontend → design).
            _template_priority = {
                "code-backend": 0,
                "code-frontend": 1,
                "design": 2,
                "research": 3,
            }
            _file_to_tasks: dict[str, list[tuple[str, str, str]]] = {}
            for aid, plan in agent_plans_data.items():
                _tpl = config_map.get(aid, {}).get("template", "")
                for st in plan.get("subtasks", []):
                    if not isinstance(st, dict):
                        continue
                    _tid = st.get("id", "")
                    for f in st.get("files", []):
                        if not isinstance(f, str):
                            continue
                        _file_to_tasks.setdefault(f, []).append(
                            (aid, _tid, _tpl),
                        )

            _auto_deps_added = 0
            for f, tasks in _file_to_tasks.items():
                if len(tasks) < 2:
                    continue
                # Sort by template priority (design writes last)
                _ordered = sorted(
                    tasks,
                    key=lambda t: _template_priority.get(t[2], 99),
                )
                # Inject dependency: each task depends on the previous
                for i in range(1, len(_ordered)):
                    _curr_aid, _curr_tid, _ = _ordered[i]
                    _prev_aid, _prev_tid, _ = _ordered[i - 1]
                    if _curr_aid == _prev_aid:
                        continue  # same agent, handled by subtask order
                    _plan = agent_plans_data.get(_curr_aid)
                    if not _plan:
                        continue
                    _dep_entry = {
                        "my_task": _curr_tid,
                        "depends_on": f"{_prev_aid}/{_prev_tid}",
                        "reason": f"file conflict: {f}",
                    }
                    _existing = _plan.setdefault("_fine_deps", [])
                    # Dedup
                    _key = (_curr_tid, f"{_prev_aid}/{_prev_tid}")
                    _already = any(
                        (e.get("my_task"), e.get("depends_on")) == _key
                        for e in _existing
                    )
                    if not _already:
                        _existing.append(_dep_entry)
                        _auto_deps_added += 1

            if _auto_deps_added:
                logger.info(
                    "[Consensus R5] Auto-injected %d file-level dep(s) "
                    "(serialize writes to shared files)",
                    _auto_deps_added,
                )

            # ── Cycle detection (DFS) ─────────────────────────────
            # [v119-A]: normalize node ids via canonical agent map so
            # that "agent-335-1-e0e4f/task-X" and
            # "Agent-335-1-e0e4f9/task-X" collapse to the same node;
            # otherwise DFS sees them as different and misses cycles.
            # Root cause of round 140/141 phantom cycle → 53min stall.
            _r5_canon_agent_map = {
                _canonicalize_agent_id(a): a
                for a in agent_plans_data.keys()
            }

            def _r5_canon_node(raw: str, fallback_aid: str = "") -> str:
                s = (raw or "").strip()
                if "/" in s:
                    aid_part, _, task_part = s.partition("/")
                    real = _r5_canon_agent_map.get(
                        _canonicalize_agent_id(aid_part),
                    ) or aid_part
                    return f"{real}/{task_part}"
                if fallback_aid:
                    return f"{fallback_aid}/{s}"
                return s

            _all_edges: list[tuple[str, str, str]] = []
            for aid, plan in agent_plans_data.items():
                for d in plan.get("_fine_deps", []):
                    my_task = d.get("my_task", "")
                    dep_on = d.get("depends_on", "")
                    src = _r5_canon_node(my_task, fallback_aid=aid)
                    dst = _r5_canon_node(dep_on)
                    _all_edges.append((src, dst, aid))

            if _all_edges:
                _adj: dict[str, list[str]] = defaultdict(list)
                _edge_owners: dict[tuple[str, str], str] = {}
                for src, dst, owner in _all_edges:
                    _adj[src].append(dst)
                    _edge_owners[(src, dst)] = owner

                # DFS cycle detection
                WHITE, GRAY, BLACK = 0, 1, 2
                _color: dict[str, int] = defaultdict(int)
                _back_edges: list[tuple[str, str]] = []

                def _dfs(u: str) -> None:
                    _color[u] = GRAY
                    for v in _adj.get(u, []):
                        if _color[v] == GRAY:
                            _back_edges.append((u, v))
                        elif _color[v] == WHITE:
                            _dfs(v)
                    _color[u] = BLACK

                all_nodes = set()
                for src, dst, _ in _all_edges:
                    all_nodes.add(src)
                    all_nodes.add(dst)
                for node in all_nodes:
                    if _color[node] == WHITE:
                        _dfs(node)

                if _back_edges:
                    logger.warning(
                        "[Consensus R5] Detected %d circular "
                        "dep(s), breaking cycles:",
                        len(_back_edges),
                    )
                    for src, dst in _back_edges:
                        logger.warning(
                            "  CYCLE: %s → %s (removed)", src, dst,
                        )
                    # Remove back-edges from agent plans
                    _back_set = set(_back_edges)
                    for aid, plan in agent_plans_data.items():
                        orig = plan.get("_fine_deps", [])
                        if not orig:
                            continue
                        cleaned = []
                        for d in orig:
                            my_task = d.get("my_task", "")
                            dep_on = d.get("depends_on", "")
                            src = _r5_canon_node(
                                my_task, fallback_aid=aid,
                            )
                            dst = _r5_canon_node(dep_on)
                            if (src, dst) in _back_set:
                                continue
                            cleaned.append(d)
                        if len(cleaned) < len(orig):
                            logger.info(
                                "[Consensus R5] %s: %d→%d deps "
                                "after cycle removal",
                                aid, len(orig), len(cleaned),
                            )
                            plan["_fine_deps"] = cleaned

        logger.info(
            "Consensus+Planning complete: spec=%s, plans=%d",
            bool(consensus),
            len(agent_plans_data),
        )

        # R5 收尾推送 —— 不依赖文件冲突触发的 R5.5 分支。
        # 若 agent 分仓无冲突,R5.5 block 不会进入,R5 (consensus_r5) 是最后
        # 一个 phase 事件;之后 graph 展开/skill 创建/agent 启动需 1-3 分钟,
        # 这段时间前端 stage indicator 卡在 R5 active,用户报告"卡在 R5"。
        # 此处统一补推 consensus_r5_5,让前端切到"R5+ 计划终稿"label 并保留
        # R5 active 状态(PHASE_TO_STAGE_IDX 映射到 4),直至 board execution
        # 推 phase="executing"(idx=5)切到全 done。
        self.sse.on_progress(
            phase="consensus_r5_5",
            message="共识完成,正在规划任务图...",
        )

        # P0-B: persist R4 per-agent task plans into AgentTaskItem so
        # the Manager 待办移交 card and sidebar agent task lists fill
        # in immediately. Failures swallowed by the helper.
        try:
            await self._publish_round4_task_items(agent_plans_data)
        except Exception:
            logger.warning(
                "Failed to publish R4 task items",
                exc_info=True,
            )

        return consensus, agent_plans_data or None

    async def _dual_write_board_task_status(
        self,
        *,
        agent_id: str,
        description: str,
        status: str,
        started_at: str | None = None,
        completed_at: str | None = None,
        duration_minutes: int | None = None,
        task_uid: str | None = None,
    ) -> None:
        """Publish a per-task lifecycle update to backend ingest.

        Routes through ``IngestTimelineView`` so a single task's status
        change (start / complete / fail) lands in ``AgentTaskItem`` with
        precise ``started_at`` / ``completed_at`` timestamps — the
        WorkSpace gantt's source of truth.

        Args:
            agent_id: Runtime agent id (matches TeamMember.agent_no).
            description: Task description; used as the upsert content key.
            status: ``in_progress`` / ``completed`` / ``failed`` (sidecar /
                a2a vocabulary; backend maps to working / done / error).
            started_at: ISO8601 when the task entered in_progress.
            completed_at: ISO8601 when the task finished.
            duration_minutes: Elapsed minutes (rounded up).
        """
        if not self.project_id or not description:
            return
        task_payload: dict = {
            "description": description[:500],
            "status": status,
        }
        if started_at:
            task_payload["started_at"] = started_at
        if completed_at:
            task_payload["completed_at"] = completed_at
        if duration_minutes is not None:
            task_payload["duration_minutes"] = duration_minutes
        if task_uid:
            task_payload["task_uid"] = task_uid
        try:
            await self.api_client.ingest_timeline_event(
                event_type="task_board_updated",
                project_id=str(self.project_id),
                agent_id=str(agent_id),
                message=f"{status}: {description[:80]}",
                metadata={
                    "tasks": [task_payload],
                    "execution_round_id": self.execution_round_id,
                    "inner_round_number": getattr(self, "_current_round", 1),
                },
            )
        except Exception:
            logger.warning(
                "Failed to dual-write task status for %s",
                agent_id, exc_info=True,
            )

    async def _flush_pending_task_status(self) -> None:
        """Active "end of round" signal for tasks left in_progress.

        Runs in the ContainerOrchestrator's run() ``finally`` block:
        any board task we received a ``board-task-start-*`` artifact for
        but never a matching completion is reported as ``error`` with
        ``completed_at=now``, so the WorkSpace gantt can close the bar
        instead of leaving it growing forever.

        This is a *signal-on-shutdown* design rather than a backend
        sweep — the orchestrator knows exactly which tasks it saw start
        and is the right authority to declare them terminated when it
        exits.  (SIGKILL paths still need a separate safety net, but
        normal failure / cancellation / completion all flow through
        here.)
        """
        if not hasattr(self, "executor") or self.executor is None:
            return
        descriptions = getattr(self.executor, "_board_task_descriptions", {})
        completed = getattr(self.executor, "_board_task_completed", set())
        agents = getattr(self.executor, "_board_task_agent", {})
        started = getattr(self.executor, "_board_task_started_at", {})
        unfinished = [tid for tid in descriptions if tid not in completed]
        if not unfinished:
            return
        logger.info(
            "[flush] orchestrator exiting with %d unfinished task(s); "
            "emitting cancel-on-exit signal",
            len(unfinished),
        )
        from datetime import datetime, timezone
        now_iso = datetime.now(timezone.utc).isoformat()
        for tid in unfinished:
            try:
                await self._dual_write_board_task_status(
                    agent_id=agents.get(tid, "") or "",
                    description=descriptions[tid],
                    status="failed",
                    started_at=started.get(tid),
                    completed_at=now_iso,
                    task_uid=tid,
                )
            except Exception:
                logger.warning(
                    "[flush] failed to emit cancel signal for %s",
                    tid, exc_info=True,
                )

    async def _publish_consensus_collab(
        self,
        *,
        phase: str,
        msg_type: str,
        round_index: int,
        sender_agent_id: str,
        sender_role: str,
        content: str,
    ) -> None:
        """Persist one round-table collaboration message.

        Routes through ``IngestTimelineView`` so the message lands in
        ``TimelineEvent`` (metadata.phase keeps the consensus stage tag)
        and is forwarded by ``_dual_write_snapshot`` to
        ``AgentCollaboration`` for the per-agent round-table card.

        R1 / R2 / R3 三阶段在 SSE 推送旁调用本 helper, 让 round 结束后
        前端仍能从 ``/api/v1/observability/timeline/?event_type=
        collaboration_message`` 按 metadata.phase 回放讨论内容. SSE 是
        transient(无 backfill), 本路径才是历史录像.

        Failures are swallowed — the consensus loop must keep running
        even if ingest is unreachable.

        Args:
            phase (`str`):
                Round-table phase tag. One of ``consensus_r1`` /
                ``consensus_r2`` / ``consensus_r3`` /
                ``consensus_r3_final``.
            msg_type (`str`):
                Message subtype mirroring SSE ``on_collaboration`` —
                ``consensus_round1`` / ``consensus_manager`` /
                ``consensus_round3`` / ``consensus_final``.
            round_index (`int`):
                Logical round index 1..3 used for client-side
                grouping.
            sender_agent_id (`str`):
                Agent runtime id or the literal ``"manager"`` for
                Manager synthesis turns.
            sender_role (`str`):
                Human-readable role label (e.g. ``"BackendAgent"`` /
                ``"Manager"``).
            content (`str`):
                Full LLM response text. Stored in ``metadata.content``
                (truncated to 8000 chars) plus ``message`` (truncated
                to 500).
        """
        if not self.project_id or not content:
            return
        try:
            await self.api_client.ingest_timeline_event(
                event_type="collaboration_message",
                project_id=str(self.project_id),
                agent_id=sender_agent_id,
                message=content[:500],
                metadata={
                    "sender_agent_id": sender_agent_id,
                    "sender_role": sender_role,
                    "content": content[:8000],
                    "msg_type": msg_type,
                    "phase": phase,
                    "round_index": round_index,
                    "execution_round_id": self.execution_round_id,
                    "inner_round_number": getattr(self, "_current_round", 1),
                },
            )
        except Exception:
            logger.debug(
                "[Consensus] collab ingest failed phase=%s sender=%s",
                phase, sender_agent_id, exc_info=True,
            )

    async def _publish_consensus_decisions(self, consensus: dict | None) -> None:
        """Push the R3 consensus dict into Django ProjectDecision rows.

        Each ``repos[]`` entry becomes one ARCHITECTURE decision (the
        framework choice per repo), each ``api_contracts[]`` entry one
        API_DESIGN decision, and top-level ``tech_stack``/``shared_env``
        keys flatten to TECH_STACK / DEPENDENCY decisions.

        Events flow through ``IngestTimelineView`` →
        ``_dual_write_snapshot`` → ``_save_project_decision``, which
        handles agent FK lookup, supersession on value change, and the
        UniqueConstraint(project, category, key, is_active=True).

        Args:
            consensus (`dict | None`):
                R2/R3 manager output. Expected keys: ``repos`` (list of
                ``{name, framework, agents, ...}``), ``api_contracts``
                (list of ``{path, method, description}``),
                ``tech_stack`` (dict), ``shared_env`` (dict).
        """
        if not consensus or not isinstance(consensus, dict):
            return
        if not self.project_id:
            return

        round_index = 3  # decisions persisted at the end of R3

        decisions: list[dict] = []

        for repo in consensus.get("repos", []) or []:
            if not isinstance(repo, dict):
                continue
            name = (repo.get("name") or "").strip()
            framework = (repo.get("framework") or "").strip()
            if not name or not framework:
                continue
            decisions.append({
                "category": "architecture",
                "key": f"repo:{name}",
                "value": framework,
                "description": (repo.get("description") or "")[:500],
            })

        for contract in consensus.get("api_contracts", []) or []:
            if not isinstance(contract, dict):
                continue
            path = (contract.get("path") or "").strip()
            method = contract.get("method") or contract.get("methods") or ""
            if isinstance(method, list):
                method = ",".join(str(m) for m in method)
            method = str(method).strip()
            if not path or not method:
                continue
            decisions.append({
                "category": "api_design",
                "key": path[:200],
                "value": method,
                "description": (contract.get("description") or "")[:500],
            })

        tech_stack = consensus.get("tech_stack") or {}
        if isinstance(tech_stack, dict):
            for k, v in tech_stack.items():
                if not v:
                    continue
                decisions.append({
                    "category": "tech_stack",
                    "key": str(k)[:200],
                    "value": str(v)[:500],
                    "description": "",
                })

        shared_env = consensus.get("shared_env") or {}
        if isinstance(shared_env, dict):
            for k, v in shared_env.items():
                if not v:
                    continue
                decisions.append({
                    "category": "dependency",
                    "key": str(k)[:200],
                    "value": str(v)[:500],
                    "description": "",
                })

        if not decisions:
            return

        logger.info(
            "[P0-A] publishing %d consensus decisions (round_id=%s)",
            len(decisions),
            self.execution_round_id,
        )

        for d in decisions:
            try:
                await self.api_client.ingest_timeline_event(
                    event_type="decision",
                    project_id=str(self.project_id),
                    agent_id="manager",
                    message=f"{d['category']}:{d['key']} = {d['value'][:80]}",
                    metadata={
                        "category": d["category"],
                        "key": d["key"],
                        "value": d["value"],
                        "description": d["description"],
                        "round_index": round_index,
                        "execution_round_id": self.execution_round_id,
                        "made_by_agent_name": "manager",
                    },
                )
            except Exception:
                logger.debug(
                    "[P0-A] one decision ingest failed; continuing",
                    exc_info=True,
                )

    async def _publish_round4_task_items(
        self, agent_plans_data: dict | None,
    ) -> None:
        """Push each agent's R4 ``subtasks`` into AgentTaskItem rows.

        Routed through ``IngestTimelineView`` with
        ``event_type='task_board_updated'`` so the existing dual-write
        snapshot path resolves agent → TeamMember via the same fuzzy
        lookup used by collaboration / thinking events.

        Args:
            agent_plans_data (`dict | None`):
                ``{agent_id: plan_dict}`` from R4. Each plan dict has
                ``subtasks`` shaped per ``_make_submit_plan_tool``:
                ``{id, description, parent_requirements, files,
                depends_on}``.
        """
        if not agent_plans_data:
            return
        if not self.project_id:
            return

        for agent_id, plan in (agent_plans_data or {}).items():
            if not isinstance(plan, dict):
                continue
            subtasks = plan.get("subtasks") or []
            if not subtasks:
                continue

            # Coerce into the shape _dual_write_snapshot expects for
            # task_board_updated: metadata.tasks = [{description,
            # status}, ...].
            tasks_payload = []
            for st in subtasks:
                if not isinstance(st, dict):
                    continue
                desc = (st.get("description") or "").strip()
                if not desc:
                    continue
                # Forward optional fields the planner may have produced
                # (duration / progress). Missing fields fall through to
                # pubsub defaults — the dual-write helper treats them
                # as None and derives sensible values.
                payload = {
                    "description": desc[:500],
                    "status": "pending",
                }
                # Carry the subtask's stable id so the later sidecar
                # start / complete artifacts upsert the same AgentTaskItem
                # row (board_task_id = "<agent_id>/<subtask_id>").
                sub_id = st.get("id") or st.get("task_id")
                if sub_id:
                    payload["task_uid"] = f"{agent_id}/{sub_id}"
                est_minutes = st.get("estimated_duration_minutes") or st.get("duration_minutes")
                if isinstance(est_minutes, (int, float)) and est_minutes > 0:
                    payload["duration_minutes"] = int(est_minutes)
                tasks_payload.append(payload)

            if not tasks_payload:
                continue

            logger.info(
                "[P0-B] publishing %d R4 tasks for agent=%s (round_id=%s)",
                len(tasks_payload), agent_id, self.execution_round_id,
            )

            try:
                await self.api_client.ingest_timeline_event(
                    event_type="task_board_updated",
                    project_id=str(self.project_id),
                    agent_id=str(agent_id),
                    message=(
                        f"R4 plan: {len(tasks_payload)} tasks for {agent_id}"
                    ),
                    metadata={
                        "tasks": tasks_payload,
                        "execution_round_id": self.execution_round_id,
                        "round_index": 4,
                        "inner_round_number": getattr(self, "_current_round", 1),
                    },
                )
            except Exception:
                logger.debug(
                    "[P0-B] one agent's task ingest failed; continuing",
                    exc_info=True,
                )

    def _enhance_scaffold_prompt_with_spec(
        self,
        original_prompt: str,
        project_spec: dict,
    ) -> str:
        """Append team consensus to the scaffold agent system prompt.

        Args:
            original_prompt: Existing system prompt for scaffold agent.
            project_spec: Consensus dict from ``_run_consensus``.

        Returns:
            Enhanced system prompt with repo/tech/contract details.
        """
        repos = project_spec.get("repos", [])
        contracts = project_spec.get("api_contracts", [])
        shared_env = project_spec.get("shared_env", {})

        parts: list[str] = [
            "\n\n## 团队圆桌共识（你必须严格执行）\n",
        ]

        if repos:
            parts.append("### 仓库结构与技术栈\n")
            for repo in repos:
                name = repo.get("name", "unnamed")
                fw = repo.get("framework", "N/A")
                lang = repo.get("language", "N/A")
                port = repo.get("port", "")
                dirs = repo.get("dirs", [])
                parts.append(f"- **{name}**: {lang} + {fw}")
                if port:
                    parts.append(f"  - 端口: {port}")
                if dirs:
                    parts.append(
                        f"  - 目录: {', '.join(str(d) for d in dirs)}"
                    )

        if contracts:
            parts.append("\n### API 契约\n")
            for c in contracts:
                path = c.get("path", "")
                method = c.get("method", "")
                provider = c.get("provider", "")
                desc = c.get("description", "")
                parts.append(
                    f"- `{method} {path}` ({provider}) — {desc}"
                )

        if shared_env:
            parts.append("\n### 共享环境变量\n")
            for k, v in shared_env.items():
                parts.append(f"- `{k}={v}`")

        parts.append(
            "\n### 你的任务\n"
            "1. 如果有多个仓库 → 创建 `.hivecore/repos.json`\n"
            "2. 按上述目录结构创建骨架文件\n"
            "3. 初始化 package.json / pyproject.toml\n"
            "4. 将 API 契约写入 /workspace/shared/contracts/\n"
        )

        return original_prompt + "\n".join(parts)

    # ------------------------------------------------------------------
    # Phase B.5: Agent Planning + AA Review
    # ------------------------------------------------------------------

    async def _run_planning_phase(
        self,
        work_nodes: list[dict],
        config_map: dict[str, dict],
        llm_config: dict,
        review_feedback: str | None = None,
    ) -> dict[str, "AgentTaskBoard"]:
        """Ask each agent to create its own execution plan.

        Each agent receives the full ProjectTaskBoard and proposes
        subtasks. Plans are collected for AA review.

        Args:
            work_nodes: Non-scaffold task nodes.
            config_map: agent_id -> config dict.
            llm_config: LLM credentials.
            review_feedback: Optional feedback from AA review (re-plan).

        Returns:
            Dict of agent_id -> AgentTaskBoard with proposed subtasks.
        """
        from hivecore_core.ones.task_board import AgentTaskBoard, TaskItem

        project_summary = self.task_board.to_summary()
        plans: dict[str, AgentTaskBoard] = {}

        # Group nodes by agent
        agent_nodes: dict[str, list[dict]] = {}
        for node in work_nodes:
            aids = (
                node.get("assigned_agent_ids")
                or node.get("agent_ids")
                or []
            )
            agent_id = aids[0] if aids else ""
            if agent_id:
                agent_nodes.setdefault(agent_id, []).append(node)

        # ── Helper: build base prompt for an agent ──────────────────
        def _build_agent_prompt(agent_id: str, nodes: list[dict]) -> str:
            """Build the planning prompt for a single agent."""
            inst = self._agent_instances.get(agent_id)
            if not inst:
                return ""

            req_parts = []
            for node in nodes:
                nid = node.get("node_id", "")
                req_text = node.get("requirement", "")
                if isinstance(req_text, dict):
                    req_text = (
                        req_text.get("description")
                        or req_text.get("notes")
                        or str(req_text)
                    )
                req_parts.append(f"- [{nid}] {req_text[:300]}")

            team_lines = []
            for aid, other_inst in self._agent_instances.items():
                if aid != agent_id:
                    team_lines.append(
                        f"- {other_inst.role} ({aid}): {other_inst.url}"
                    )

            prompt = (
                "## Planning Phase\n\n"
                "You are creating an execution plan. Do NOT write any code yet.\n\n"
                f"## Project Task Board\n\n{project_summary}\n\n"
                f"## Your Assigned Requirements\n\n"
                + "\n".join(req_parts)
                + "\n\n"
            )

            if team_lines:
                prompt += (
                    "## Team Members (A2A Endpoints)\n\n"
                    + "\n".join(team_lines)
                    + "\n\n"
                )

            prompt += (
                "## Shared Directory\n\n"
                f"- `{self._shared_dir}/contracts/` — API schemas and "
                "interface agreements\n"
                f"- `{self._shared_dir}/messages/` — notes to other agents\n"
            )

            refs_index = os.path.join(
                self._shared_dir, "references", "_index.md"
            )
            if os.path.isfile(refs_index):
                prompt += (
                    f"- `{self._shared_dir}/references/` — **User-uploaded "
                    "reference files** (requirements docs, specs, images). "
                    f"Read `{refs_index}` for the full manifest.\n"
                    "\n**IMPORTANT**: Review the reference files BEFORE "
                    "planning. They contain the user's original documents "
                    "and may define requirements, constraints, or data "
                    "schemas that affect your plan.\n"
                )

            proto_dir = os.path.join(self._shared_dir, "prototypes")
            if os.path.isdir(proto_dir) and os.listdir(proto_dir):
                prompt += (
                    f"- `{proto_dir}/` — **UI/UX design prototypes** from "
                    "the requirement phase. Review for visual design "
                    "guidance, page layouts, and component specifications.\n"
                )

            prompt += "\n"

            # Inject team consensus if available
            for _spec_file in ("project_spec.json", "fix_strategy.json"):
                _spec_path = os.path.join(self._shared_dir, _spec_file)
                if os.path.isfile(_spec_path):
                    try:
                        with open(_spec_path, encoding="utf-8") as _sf:
                            _spec_content = _sf.read()[:3000]
                        prompt += (
                            "## 团队共识\n\n"
                            f"```json\n{_spec_content}\n```\n\n"
                        )
                    except Exception:
                        pass
                    break

            _acc_feedback = self.config.get("acceptance_feedback")
            if _acc_feedback:
                prompt += (
                    "## Previous Round Acceptance Feedback\n\n"
                    "The previous execution round did NOT pass acceptance. "
                    "Address these issues in your plan:\n\n"
                )
                if isinstance(_acc_feedback, list):
                    prompt += "\n".join(f"- {f}" for f in _acc_feedback)
                else:
                    prompt += str(_acc_feedback)
                prompt += (
                    "\n\n**Focus on fixing failed items. "
                    "Requirements that passed should be maintained.**\n\n"
                )

            # v115-2b: surface prior-round task failures to LLM planner
            prior_failures = self._last_accept_prior_failures or []
            if prior_failures:
                _pf_lines = []
                for pf in prior_failures[:10]:
                    _pf_lines.append(
                        f"- {pf.get('agent_id', '?')}/"
                        f"{pf.get('task_id', '?')}: "
                        f"{(pf.get('last_error', '') or '')[:200]}"
                    )
                prompt += (
                    "## Prior Round Failures (v115-2b)\n"
                    "上一轮有以下 task 执行失败（非评分不足，而是 Bash/Edit/"
                    "Write 报错）。请在本轮 plan 中**优先**包含修复步骤：\n"
                    + "\n".join(_pf_lines) + "\n\n"
                )
                # Consume after injecting into first agent's prompt
                self._last_accept_prior_failures = []

            if review_feedback:
                prompt += (
                    "## AA Review Feedback (address these issues)\n\n"
                    f"{review_feedback}\n\n"
                )

            # Show existing workspace files in incremental rounds
            if self.config.get("_incremental_round"):
                file_list = self._get_workspace_file_list()
                if file_list:
                    prompt += (
                        "## 已有代码（来自上一轮）\n\n"
                        "以下文件已存在于工作空间，你需要在此基础上修复，"
                        "不要从头重写：\n"
                        f"{file_list}\n\n"
                    )

            # v116-2d: spec-first / codegen directive
            prompt += (
                "\n\n## CRITICAL: 契约先行 (v116-2d)\n\n"
                "API 契约 `shared/contracts/api_spec.yaml` 是唯一 source "
                "of truth.\n\n"
                "- **前端禁止 hardcode URL** — 使用 codegen 工具 "
                "(见 `/opt/skills/contract-codegen/SKILL.md`) 从 spec "
                "生成 client, 然后 import generated method 调用.\n"
                "- **后端禁止添加 spec 外路由** — 新端点先改 spec + "
                "commit, 再 codegen stub 再实现.\n"
                "- 违反 → R+ acceptance 检测到 drift → fatal_files → "
                "selective revert 回退违规文件.\n"
            )

            # v116-3a: inject Backend Live Routes
            try:
                import os as _os2, json as _json2
                _state_path = os.path.join(self._shared_dir, "agent_states.json")
                if _os2.path.exists(_state_path):
                    with open(_state_path, encoding="utf-8") as _f2:
                        _states = _json2.load(_f2)
                    _live_routes = []
                    for _aid, _s in _states.items():
                        if _s.get("running") and (_s.get("routes_declared") or []):
                            _live_routes.append(
                                f"- {_aid} (port {_s.get('port')}): "
                                + ", ".join(
                                    (_s.get("routes_declared") or [])[:20]
                                )
                            )
                    if _live_routes:
                        prompt += (
                            "\n\n## Backend Live Routes (v116-3a)\n\n"
                            "以下 agent 的后端 API **已经在运行**, 前端可以直调"
                            "（不要 Mock）:\n"
                            + "\n".join(_live_routes) + "\n"
                        )
            except Exception:
                pass

            return prompt

        # ── Helper: JSON output format instructions ─────────────
        _output_format = (
            '## Output Format (P-G.5 unified tool-use)\n\n'
            'You have two tools available:\n'
            '1. `lookup_skills(query)` — discover what skills exist in '
            'the catalog (call 0+ times with relevant keywords before '
            'submitting the plan).\n'
            '2. `submit_plan(...)` — submit the structured execution '
            'plan. Call this exactly once when ready.\n\n'
            'Plan shape (passed as `submit_plan` arguments):\n'
            '```json\n'
            '{\n'
            '  "subtasks": [\n'
            '    {"id": "sub-1", "description": "...", '
            '"parent_requirements": ["req-xxx"], '
            '"files": ["path/to/file.py"]},\n'
            '    {"id": "sub-2", "description": "...", '
            '"parent_requirements": ["req-xxx", "req-yyy"], '
            '"depends_on": ["sub-1"], "files": ["..."]}\n'
            '  ],\n'
            '  "dependencies_on_others": [\n'
            '    {"agent": "agent-id", "what": "API schema", '
            '"blocking": false}\n'
            '  ],\n'
            '  "estimated_files": ["src/models.py", "src/api.py"],\n'
            '  "repos": [\n'
            '    {"name": "backend", "skills": [\n'
            '      {"name": "django-orm-basics", "source": "catalog", '
            '"reason": "..."}\n'
            '    ]}\n'
            '  ]\n'
            '}\n'
            '```\n\n'
            'Rules:\n'
            '- **First call `lookup_skills`** with keywords matching '
            'your tech stack (e.g. "django", "react", "playwright") '
            'so you know which catalog skills can be requested.\n'
            '- Only plan what is assigned to you\n'
            '- Be specific about files you will create/modify\n'
            '- Each subtask MUST include `parent_requirements`: the list of '
            'requirement IDs (e.g. ["req-123"]) that this subtask implements. '
            'Use the exact IDs from "Your Assigned Requirements" above.\n'
            '- Declare dependencies on other agents if any\n'
            '- In `repos[].skills`, mark `source: catalog` for skills '
            'found via `lookup_skills` (user-approval gated) or '
            '`source: create` for skills that should be authored this '
            'round inside the container.\n'
            '- **Your LAST subtask MUST be self-verification** (max 10 tool calls):\n'
            '  **(1) FIRST: write startup manifest** — '
            'write `/workspace/shared/startup_{your_agent_id}.json` '
            'IMMEDIATELY. Format: '
            '`{"services":[{"name":"...","cwd":"./","install":"...","build":"...",'
            '"start":"...","port":N,"health":"..."}]}`. '
            'Rules: `start` must work in a clean shell; '
            'if `build` is set, `start` must serve build output '
            '(e.g. `npx vite preview`, `node dist/server.js`); '
            '`health`: `/` for frontend, `/health` for backend; '
            'NEVER `/docs`.\n'
            '  **(2) install + build** — run install and build. '
            '**Build MUST pass.** If build fails, fix the code errors '
            'and retry until it passes. Do NOT skip this step.\n'
            '  **(3) start + curl** — start the service, curl health '
            'endpoint to confirm it responds.\n'
            '  This task is NOT complete until build passes. '
            'Do NOT write test files. '
            'Do NOT write startup_manifest.json — use YOUR agent ID '
            'in the filename.\n'
        )

        # ── Helper: parse results into AgentTaskBoard ───────────
        def _results_to_boards(
            agent_ids: list[str],
            results: list,
        ) -> tuple[dict[str, "AgentTaskBoard"], dict[str, dict]]:
            """Parse planning results into AgentTaskBoards.

            Returns:
                (boards, raw_plans) where raw_plans maps agent_id
                to the parsed JSON dict for sharing in Round 2.
            """
            boards: dict[str, AgentTaskBoard] = {}
            raw: dict[str, dict] = {}
            for agent_id, res in zip(agent_ids, results):
                if isinstance(res, Exception) or not isinstance(res, dict):
                    logger.warning("[%s] Planning failed: %s", agent_id, res)
                    continue
                output_text = res.get("output_text", "")
                if not res.get("success") and not output_text.strip():
                    logger.warning(
                        "[%s] Planning task failed: %s",
                        agent_id, res.get("error", "")[:200],
                    )
                    continue

                plan_data = self._parse_plan_output(output_text)
                raw[agent_id] = plan_data

                cfg = config_map.get(agent_id, {})
                board = AgentTaskBoard(
                    agent_id=agent_id,
                    agent_name=cfg.get("role", agent_id),
                    role=cfg.get("role", "developer"),
                )

                for st in plan_data.get("subtasks", []):
                    _st_d = st.get("description", "")
                    _cw2 = st.get("_contract_warnings", [])
                    if _cw2:
                        _st_d += (
                            "\n\n## 接口约束\n"
                            + "\n".join(f"- {w}" for w in _cw2)
                        )
                    _st_d += (
                        "\n\n## 开始前必读\n"
                        "- 端口和地址配置: "
                        "`/workspace/shared/services.json`"
                        "（**不要自行选择端口**）\n"
                        "- API 契约: "
                        "`/workspace/shared/contracts/`"
                    )
                    task = TaskItem(
                        task_id=st.get("id", f"sub-{agent_id}"),
                        description=_st_d,
                        metadata={
                            "files": ",".join(st.get("files", [])),
                            "depends_on": ",".join(
                                st.get("depends_on", [])
                            ),
                            "parent_requirements": ",".join(
                                st.get("parent_requirements", [])
                            ),
                        },
                    )
                    board.add_task(task)

                deps = plan_data.get("dependencies_on_others", [])
                if deps:
                    board.tasks.setdefault("_meta", TaskItem(
                        task_id="_meta",
                        description="Agent dependencies metadata",
                    ))
                    board.tasks["_meta"].metadata["cross_deps"] = (
                        json.dumps(deps, ensure_ascii=False)
                    )

                boards[agent_id] = board
                logger.info(
                    "[%s] Plan: %d subtasks, %d files",
                    agent_id,
                    len(plan_data.get("subtasks", [])),
                    len(plan_data.get("estimated_files", [])),
                )
            return boards, raw

        # ── P-G.5 方案 C revert ───────────────────────────────────
        #
        # The earlier P-G.5 hotfix (927f765e) added a multi-turn
        # tool_use loop here so single-agent rounds could call
        # ``lookup_skills`` + ``submit_plan``. Plan C deprecates that
        # path entirely: ``_run_consensus`` now handles single-agent
        # rounds (R1/R2/R3 skipped, R4 unchanged) and is the single
        # producer of ``consensus_plans``. ``_run_planning_phase`` is
        # only reached if consensus aborted before producing plans —
        # in which case we should surface that as a deployment error,
        # not silently spend more tokens. The closure below is a
        # no-op stub kept so callers still get a structured failure
        # result without taking on a second LLM call.
        async def _call_planning_llm(prompt: str) -> dict:
            """Deprecated stub — kept only so the dead fallback path
            (``elif enable_planning and ready_agents and work_nodes``)
            returns an explicit failure shape instead of crashing.
            See P-G.5 方案 C: ``_run_consensus`` is now the single
            plan producer for both single- and multi-agent rounds.
            """
            logger.warning(
                "[P-G.5 C] _run_planning_phase fallback was hit but "
                "consensus_plans should have populated. Treating as "
                "no-op; the round will continue without these plans.",
            )
            return {
                "success": False,
                "output_text": "",
                "error": (
                    "P-G.5 C: _run_planning_phase is deprecated; "
                    "single-agent rounds should obtain plans via "
                    "_run_consensus R4."
                ),
            }

        # Historical note: the body that used to live here ran a
        # multi-turn ``lookup_skills`` + ``submit_plan`` tool loop
        # (P-G.5 hotfix 927f765e). It has been removed because
        # ``_run_consensus`` now runs that loop for both single- and
        # multi-agent rounds (P-G.5 方案 C). If you reach this point in
        # the source it means you are reading the dead fallback path —
        # the live producer is ``_run_consensus._call_agent_plan_tool``
        # near the R4 section. Reinstating the per-agent LLM call here
        # would re-introduce the architectural asymmetry that this
        # refactor removed.
        # ==============================================================
        # Round 1: Independent draft plans
        # ==============================================================
        self.sse.on_progress(
            phase="planning",
            message="Agents creating execution plans (draft)...",
        )

        coros = []
        agent_ids_ordered: list[str] = []

        for agent_id, nodes in agent_nodes.items():
            inst = self._agent_instances.get(agent_id)
            if not inst:
                continue
            prompt = _build_agent_prompt(agent_id, nodes)
            if not prompt:
                continue
            prompt += _output_format

            self.sse.on_agent_status(
                f"plan-{agent_id}", inst.role, "working",
                "Planning...",
            )
            coros.append(_call_planning_llm(prompt))
            agent_ids_ordered.append(agent_id)

        if not coros:
            return plans

        draft_results = await asyncio.gather(
            *coros, return_exceptions=True
        )
        draft_boards, draft_plans = _results_to_boards(
            agent_ids_ordered, draft_results
        )

        # Emit draft plans as collaboration events for frontend visibility
        for aid, plan_data in draft_plans.items():
            cfg = config_map.get(aid, {})
            role = cfg.get("role", aid)
            subtasks = plan_data.get("subtasks", [])
            files = plan_data.get("estimated_files", [])
            summary_lines = [f"计划 {len(subtasks)} 个子任务:"]
            for st in subtasks[:8]:
                f_list = ", ".join(st.get("files", []))
                desc = st.get("description", "")[:80]
                summary_lines.append(
                    f"  • {desc}" + (f" [{f_list}]" if f_list else "")
                )
            if files:
                summary_lines.append(f"涉及文件: {', '.join(files[:10])}")
            self.sse.on_collaboration(
                sender_agent_id=aid,
                sender_role=role,
                msg_type="plan_draft",
                content="\n".join(summary_lines),
            )
            await self._publish_consensus_collab(
                phase="planning",
                msg_type="plan_draft",
                round_index=4,
                sender_agent_id=aid,
                sender_role=role,
                content="\n".join(summary_lines),
            )

        # If only one agent, skip negotiation round
        if len(draft_plans) <= 1:
            plans.update(draft_boards)
            return plans

        # ==============================================================
        # Round 2: Negotiation — each agent sees all other drafts
        # ==============================================================
        self.sse.on_progress(
            phase="planning",
            message="Agents reviewing each other's plans...",
        )

        # Build a summary of all draft plans for sharing
        all_drafts_text = ""
        for aid, plan_data in draft_plans.items():
            cfg = config_map.get(aid, {})
            role = cfg.get("role", aid)
            subtasks = plan_data.get("subtasks", [])
            files = plan_data.get("estimated_files", [])
            cross_deps = plan_data.get("dependencies_on_others", [])
            lines = [f"### {role} ({aid})"]
            lines.append(f"Subtasks ({len(subtasks)}):")
            for st in subtasks:
                f_list = ", ".join(st.get("files", []))
                lines.append(
                    f"  - {st.get('id','?')}: "
                    f"{st.get('description','')[:120]}"
                    + (f" [{f_list}]" if f_list else "")
                )
            if files:
                lines.append(f"Files: {', '.join(files)}")
            if cross_deps:
                for d in cross_deps:
                    lines.append(
                        f"Depends on {d.get('agent','?')}: "
                        f"{d.get('what','')}"
                    )
            lines.append("")
            all_drafts_text += "\n".join(lines)

        coros2 = []
        agent_ids_ordered2: list[str] = []

        for agent_id, nodes in agent_nodes.items():
            inst = self._agent_instances.get(agent_id)
            if not inst or agent_id not in draft_plans:
                continue

            # Build other agents' plans (exclude self)
            others_text = ""
            for aid, plan_data in draft_plans.items():
                if aid == agent_id:
                    continue
                cfg = config_map.get(aid, {})
                role = cfg.get("role", aid)
                subtasks = plan_data.get("subtasks", [])
                files = plan_data.get("estimated_files", [])
                lines = [f"### {role}"]
                for st in subtasks:
                    f_list = ", ".join(st.get("files", []))
                    lines.append(
                        f"  - {st.get('description','')[:120]}"
                        + (f" [{f_list}]" if f_list else "")
                    )
                if files:
                    lines.append(f"  Files: {', '.join(files)}")
                lines.append("")
                others_text += "\n".join(lines)

            # Own draft as full JSON for accurate revision
            own_plan = draft_plans[agent_id]
            own_json = json.dumps(
                own_plan, indent=2, ensure_ascii=False
            )[:3000]

            prompt = _build_agent_prompt(agent_id, nodes)
            prompt += (
                "## Round 2: Plan Negotiation\n\n"
                "You already created a draft plan. Now review your "
                "teammates' plans and revise yours to avoid conflicts.\n\n"
                "### Your Draft Plan\n\n"
                "```json\n" + own_json + "\n```\n\n"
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
            )
            prompt += _output_format

            self.sse.on_agent_status(
                f"plan-{agent_id}", inst.role, "working",
                "Revising plan...",
            )
            coros2.append(_call_planning_llm(prompt))
            agent_ids_ordered2.append(agent_id)

        if not coros2:
            plans.update(draft_boards)
            return plans

        revised_results = await asyncio.gather(
            *coros2, return_exceptions=True
        )
        revised_boards, revised_plans = _results_to_boards(
            agent_ids_ordered2, revised_results
        )

        # Emit revised plans as collaboration events
        for aid, plan_data in revised_plans.items():
            cfg = config_map.get(aid, {})
            role = cfg.get("role", aid)
            subtasks = plan_data.get("subtasks", [])
            files = plan_data.get("estimated_files", [])
            cross_deps = plan_data.get("dependencies_on_others", [])
            summary_lines = [f"修订后 {len(subtasks)} 个子任务:"]
            for st in subtasks[:8]:
                f_list = ", ".join(st.get("files", []))
                desc = st.get("description", "")[:80]
                summary_lines.append(
                    f"  • {desc}" + (f" [{f_list}]" if f_list else "")
                )
            if files:
                summary_lines.append(f"涉及文件: {', '.join(files[:10])}")
            if cross_deps:
                for d in cross_deps:
                    summary_lines.append(
                        f"依赖 {d.get('agent','')}: {d.get('what','')}"
                    )
            self.sse.on_collaboration(
                sender_agent_id=aid,
                sender_role=role,
                msg_type="plan_revision",
                content="\n".join(summary_lines),
            )
            await self._publish_consensus_collab(
                phase="planning",
                msg_type="plan_revision",
                round_index=4,
                sender_agent_id=aid,
                sender_role=role,
                content="\n".join(summary_lines),
            )

        # Use revised plans; fall back to draft for agents that
        # failed the revision round.
        for agent_id in agent_ids_ordered:
            if agent_id in revised_boards:
                plans[agent_id] = revised_boards[agent_id]
            elif agent_id in draft_boards:
                plans[agent_id] = draft_boards[agent_id]

        logger.info(
            "Planning complete: %d drafted, %d revised",
            len(draft_boards), len(revised_boards),
        )

        return plans

    @staticmethod
    def _parse_plan_output(output: str) -> dict[str, Any]:
        """Extract JSON plan from agent output."""
        import re

        # Strip <think>...</think> blocks (reasoning models like MiniMax)
        output = re.sub(r"<think>.*?</think>", "", output, flags=re.DOTALL).strip()

        json_match = re.search(
            r"```(?:json)?\s*\n(.*?)\n```", output, re.DOTALL
        )
        if json_match:
            try:
                return json.loads(json_match.group(1))
            except json.JSONDecodeError:
                pass

        try:
            return json.loads(output.strip())
        except (json.JSONDecodeError, ValueError):
            pass

        return {"subtasks": [], "estimated_files": []}

    def _expand_graph_with_subtasks(
        self,
        graph_data: dict[str, Any],
        work_nodes: list[dict],
        agent_plans: dict[str, "AgentTaskBoard"],
        config_map: dict[str, dict],
    ) -> tuple[dict[str, Any], list[dict]]:
        """Expand graph_data by replacing work nodes with subtask nodes.

        Each agent's planned subtasks become individual executable nodes.
        The original requirement nodes are removed from the execution graph
        but tracked via _req_to_subtasks / _subtask_to_reqs mappings so
        that requirement-level completion can be derived.

        Subtask intra-agent dependencies (depends_on within the same agent)
        are converted to graph edges. Cross-agent dependencies declared in
        ``dependencies_on_others`` are resolved to the last subtask of the
        target agent (conservative: wait until that agent finishes).

        Nodes without plans (agent didn't produce subtasks) are kept as-is.

        Args:
            graph_data: Original graph dict with nodes + node_dependencies.
            work_nodes: Non-scaffold nodes from the original graph.
            agent_plans: agent_id -> AgentTaskBoard from B.5 planning.
            config_map: agent_id -> config dict.

        Returns:
            Tuple of (expanded_graph_data, expanded_work_nodes).
        """
        original_deps = graph_data.get("node_dependencies", {})
        work_node_map = {n["node_id"]: n for n in work_nodes}

        # Group work nodes by agent
        agent_work_nodes: dict[str, list[str]] = {}
        for node in work_nodes:
            aids = (
                node.get("assigned_agent_ids")
                or node.get("agent_ids")
                or []
            )
            agent_id = aids[0] if aids else ""
            if agent_id:
                agent_work_nodes.setdefault(agent_id, []).append(
                    node["node_id"]
                )

        expanded_nodes: list[dict] = []
        expanded_deps: dict[str, list[str]] = {}
        # Track last subtask per agent for cross-agent dependency resolution
        agent_last_subtask: dict[str, str] = {}
        # Track first subtask per agent (inherits original node's incoming deps)
        agent_first_subtasks: dict[str, list[str]] = {}

        # Nodes that had no plan — keep original
        kept_node_ids: set[str] = set()

        for agent_id, req_node_ids in agent_work_nodes.items():
            board = agent_plans.get(agent_id)
            subtasks = [
                (tid, t) for tid, t in (board.tasks if board else {}).items()
                if tid != "_meta"
            ] if board else []

            if not subtasks:
                # No plan for this agent — keep original nodes
                for nid in req_node_ids:
                    kept_node_ids.add(nid)
                    node_copy = dict(work_node_map[nid])
                    # Ensure parent_reqs is set so topology can map to
                    # requirements (this node IS the requirement itself)
                    meta = dict(node_copy.get("metadata") or {})
                    if "parent_reqs" not in meta:
                        meta["parent_reqs"] = nid
                    node_copy["metadata"] = meta
                    expanded_nodes.append(node_copy)
                    # Map this node as its own "subtask" for requirement
                    # completion tracking
                    self._req_to_subtasks.setdefault(nid, set()).add(nid)
                    self._subtask_to_reqs[nid] = {nid}
                    # Preserve original dependencies
                    orig = original_deps.get(nid, [])
                    if orig:
                        expanded_deps[nid] = list(orig)
                continue

            # Build subtask nodes
            cfg = config_map.get(agent_id, {})
            subtask_id_map: dict[str, str] = {}  # local id -> global id
            first_ids: list[str] = []
            last_id = ""

            for task_id, task_item in subtasks:
                # Global subtask node_id: agent_id/local_id
                global_id = f"{agent_id}/{task_id}"
                subtask_id_map[task_id] = global_id

                # Determine which requirement(s) this subtask implements.
                # Primary: Agent declares parent_requirements in plan JSON
                declared_parents = [
                    p.strip()
                    for p in task_item.metadata.get(
                        "parent_requirements", ""
                    ).split(",")
                    if p.strip()
                ]
                # Filter to only valid req IDs assigned to this agent
                matched_reqs = [
                    r for r in declared_parents if r in req_node_ids
                ]
                # Fallback: if Agent didn't declare, leave empty
                # (avoids "all subtasks → all reqs" problem)

                subtask_node = {
                    "node_id": global_id,
                    "requirement": task_item.description,
                    "assigned_agent_ids": [agent_id],
                    "agent_ids": [agent_id],
                    "metadata": {
                        "agent_name": cfg.get("role", agent_id),
                        "is_subtask": True,
                        "parent_reqs": ",".join(matched_reqs),
                        "files": task_item.metadata.get("files", ""),
                    },
                }
                expanded_nodes.append(subtask_node)

                # Map subtask → requirements
                mapped_reqs = set(matched_reqs) if matched_reqs else set(req_node_ids)
                self._subtask_to_reqs[global_id] = mapped_reqs
                for rid in mapped_reqs:
                    self._req_to_subtasks.setdefault(rid, set()).add(
                        global_id
                    )

                # Intra-agent dependencies
                local_deps = task_item.metadata.get("depends_on", "")
                dep_ids = [
                    d.strip() for d in local_deps.split(",") if d.strip()
                ]
                resolved = []
                for d in dep_ids:
                    if d in subtask_id_map:
                        resolved.append(subtask_id_map[d])
                if resolved:
                    expanded_deps[global_id] = resolved
                else:
                    first_ids.append(global_id)

                last_id = global_id

            if not first_ids:
                # All subtasks had depends_on — first created is the root
                first_ids = [subtask_id_map[subtasks[0][0]]]

            agent_first_subtasks[agent_id] = first_ids
            agent_last_subtask[agent_id] = last_id

        # ── Cross-agent dependency resolution ────────────────────
        # Priority: Round 5 fine-grained deps > Round 4 coarse deps
        #           > heuristic requirement-level deps

        # Collect fine-grained deps from Round 5 (_fine_deps)
        # Build a global subtask_id_map: local_id -> global_id
        # across ALL agents (Round 5 deps reference local IDs).
        global_subtask_map: dict[str, str] = {}
        for agent_id, board in agent_plans.items():
            subtasks = [
                (tid, t)
                for tid, t in (board.tasks if board else {}).items()
                if tid != "_meta"
            ] if board else []
            for task_id, _ in subtasks:
                global_id = f"{agent_id}/{task_id}"
                global_subtask_map[task_id] = global_id
                # Also map with agent prefix for explicit references
                global_subtask_map[global_id] = global_id

        # Check if ANY agent declared fine-grained deps (Round 5)
        # Fine deps are stored in the _meta task's metadata as JSON.
        has_fine_deps = False
        all_fine_deps: dict[str, list[dict]] = {}
        for agent_id, board in agent_plans.items():
            meta = board.tasks.get("_meta")
            if meta and meta.metadata.get("fine_deps"):
                try:
                    fine = json.loads(meta.metadata["fine_deps"])
                    if fine:
                        all_fine_deps[agent_id] = fine
                        has_fine_deps = True
                except (json.JSONDecodeError, ValueError):
                    pass

        if has_fine_deps:
            # ── Round 5 fine-grained: subtask → subtask ──────────
            # Agent declared exactly which subtask depends on which.
            # No heuristic or coarse-grained fallback needed.
            #
            # C1: LLM often returns short agent id (agent-335-1-e0e4f)
            # while the system uses long form (Agent-335-1-e0e4f9).
            # Build a canonical-id lookup to auto-correct drift rather
            # than silently dropping the dep (root cause of v93 losing
            # 11/19 deps → 63 min watchdog stall).
            _agent_canon_map = {
                _canonicalize_agent_id(a): a
                for a in agent_plans.keys()
            }
            for agent_id in agent_work_nodes:
                fine_deps = all_fine_deps.get(agent_id, [])
                for dep in fine_deps:
                    if not isinstance(dep, dict):
                        continue
                    my_task = dep.get("my_task", "")
                    depends_on = dep.get("depends_on", "")
                    if not my_task or not depends_on:
                        continue
                    # Resolve to global IDs.  Strict: if we can't map
                    # the LLM-provided id to a real subtask, skip the
                    # dep rather than inject a phantom — a phantom dep
                    # never completes and blocks the waiter forever.
                    my_global = global_subtask_map.get(
                        my_task,
                        global_subtask_map.get(
                            f"{agent_id}/{my_task}", ""
                        ),
                    )
                    dep_global = global_subtask_map.get(depends_on, "")
                    if not dep_global and "/" in depends_on:
                        aid_part, _, task_part = depends_on.partition(
                            "/"
                        )
                        dep_global = global_subtask_map.get(
                            task_part, "",
                        )
                        if not dep_global:
                            # C1: try canonicalized agent id
                            real_aid = _agent_canon_map.get(
                                _canonicalize_agent_id(aid_part), "",
                            )
                            if real_aid:
                                canon_key = f"{real_aid}/{task_part}"
                                dep_global = global_subtask_map.get(
                                    canon_key, "",
                                )
                                if dep_global:
                                    logger.warning(
                                        "Fine dep canonicalized: "
                                        "'%s' → '%s'",
                                        depends_on, canon_key,
                                    )
                    if not my_global or not dep_global:
                        logger.warning(
                            "Fine dep dropped (unresolved id): "
                            "%s → %s (legal targets: %s)",
                            my_task, depends_on,
                            sorted(_agent_canon_map.values())[:5],
                        )
                        continue
                    existing = expanded_deps.setdefault(my_global, [])
                    if dep_global not in existing:
                        existing.append(dep_global)
                        logger.info(
                            "Fine dep: %s → %s",
                            my_global, dep_global,
                        )
        else:
            # ── Fallback: coarse-grained from heuristic + Round 4 ─
            node_to_agent: dict[str, str] = {}
            for agent_id, nids in agent_work_nodes.items():
                for nid in nids:
                    node_to_agent[nid] = agent_id

            scaffold_ids = {
                n["node_id"] for n in graph_data.get("nodes", [])
                if (n.get("metadata") or {}).get("is_scaffold")
            }

            for agent_id, first_ids in agent_first_subtasks.items():
                incoming_agents: set[str] = set()
                for nid in agent_work_nodes.get(agent_id, []):
                    for dep_nid in original_deps.get(nid, []):
                        dep_agent = node_to_agent.get(dep_nid, "")
                        if dep_agent and dep_agent != agent_id:
                            incoming_agents.add(dep_agent)
                        elif dep_nid in kept_node_ids or dep_nid in scaffold_ids:
                            for fid in first_ids:
                                expanded_deps.setdefault(
                                    fid, [],
                                ).append(dep_nid)

                for dep_agent in incoming_agents:
                    dep_last = agent_last_subtask.get(dep_agent)
                    if dep_last:
                        for fid in first_ids:
                            expanded_deps.setdefault(
                                fid, [],
                            ).append(dep_last)

            # Round 4 coarse cross-agent deps
            for agent_id, board in agent_plans.items():
                meta = board.tasks.get("_meta")
                if not meta:
                    continue
                cross_deps_raw = meta.metadata.get("cross_deps", "")
                if not cross_deps_raw:
                    continue
                try:
                    cross_deps = json.loads(cross_deps_raw)
                except (json.JSONDecodeError, ValueError):
                    continue

                first_ids = agent_first_subtasks.get(agent_id, [])
                for dep in cross_deps:
                    if not isinstance(dep, dict):
                        continue
                    target_agent = dep.get("agent", "")
                    blocking = dep.get("blocking", False)
                    if not blocking or not target_agent:
                        continue
                    dep_last = agent_last_subtask.get(target_agent)
                    if dep_last:
                        for fid in first_ids:
                            existing = expanded_deps.setdefault(
                                fid, [],
                            )
                            if dep_last not in existing:
                                existing.append(dep_last)

        # Merge scaffold node (unchanged) back into expanded graph
        scaffold_nodes = [
            n for n in graph_data.get("nodes", [])
            if (n.get("metadata") or {}).get("is_scaffold")
        ]

        all_nodes = scaffold_nodes + expanded_nodes

        # Plan-time dependency validity check: every dep target must
        # exist in the final node set.  R5.5 plan revisions can remove
        # subtasks that Round 5 fine-deps still reference; without
        # this pass those references become phantom deps that no
        # agent can ever satisfy, and we deadlock in execute_board's
        # wait-forever loop.
        _all_node_ids = {n["node_id"] for n in all_nodes}
        _dropped_count = 0
        for _src, _deps in list(expanded_deps.items()):
            _kept = [d for d in _deps if d in _all_node_ids]
            if len(_kept) != len(_deps):
                _dropped_count += len(_deps) - len(_kept)
                logger.warning(
                    "Plan-time dep validity: dropped %d phantom "
                    "dep(s) on %s → %s",
                    len(_deps) - len(_kept), _src,
                    [d for d in _deps if d not in _all_node_ids],
                )
                if _kept:
                    expanded_deps[_src] = _kept
                else:
                    expanded_deps.pop(_src, None)
        if _dropped_count:
            logger.info(
                "Plan-time validity: dropped %d phantom dep(s) total",
                _dropped_count,
            )
        # Scaffold deps stay as-is
        for sn in scaffold_nodes:
            sid = sn["node_id"]
            orig = original_deps.get(sid, [])
            if orig:
                expanded_deps.setdefault(sid, list(orig))

        expanded_graph = {
            "nodes": all_nodes,
            "node_dependencies": expanded_deps,
        }

        expanded_work = [
            n for n in expanded_nodes
            if not (n.get("metadata") or {}).get("is_scaffold")
        ]

        logger.info(
            "Graph expanded: %d original nodes -> %d subtask nodes "
            "(%d requirement mappings)",
            len(work_nodes),
            len(expanded_work),
            len(self._req_to_subtasks),
        )

        return expanded_graph, expanded_work

    def _check_requirement_completion(
        self,
        subtask_id: str,
        completed: set[str],
    ) -> None:
        """Check if completing a subtask completes any parent requirements.

        When all subtasks for a requirement are in ``completed``, marks
        the requirement's global task as completed on the TaskBoard.

        Args:
            subtask_id: The subtask node_id that just completed.
            completed: Set of all completed node_ids so far.
        """
        from hivecore_core.ones.task_board import TaskItemStatus

        parent_reqs = self._subtask_to_reqs.get(subtask_id, set())
        for req_id in parent_reqs:
            sibling_subtasks = self._req_to_subtasks.get(req_id, set())
            if not sibling_subtasks:
                continue
            if sibling_subtasks.issubset(completed):
                # All subtasks for this requirement are done
                if req_id in self.task_board.global_tasks:
                    task = self.task_board.global_tasks[req_id]
                    if task.status != TaskItemStatus.COMPLETED:
                        task.complete(
                            f"All {len(sibling_subtasks)} subtasks completed"
                        )
                        logger.info(
                            "Requirement %s completed "
                            "(%d/%d subtasks done)",
                            req_id,
                            len(sibling_subtasks),
                            len(sibling_subtasks),
                        )

    async def _run_aa_review(
        self,
        agent_plans: dict[str, "AgentTaskBoard"],
        llm_config: dict,
    ) -> tuple[bool, str]:
        """AA reviews all agent plans for coverage and conflicts.

        Uses Claude Code CLI to analyze whether all requirements
        are covered and no critical file conflicts exist.

        Args:
            agent_plans: agent_id -> AgentTaskBoard with proposed subtasks.
            llm_config: LLM credentials.

        Returns:
            Tuple of (approved, feedback_string).
        """
        if not agent_plans:
            return True, ""

        # Build review context
        plan_summaries = []
        all_files: dict[str, list[str]] = {}  # file -> [agent_ids]

        for agent_id, board in agent_plans.items():
            tasks_desc = []
            for tid, task in board.tasks.items():
                if tid == "_meta":
                    continue
                files = task.metadata.get("files", "")
                tasks_desc.append(
                    f"  - {task.description}"
                    + (f" (files: {files})" if files else "")
                )

                # Track file conflicts
                for f in files.split(","):
                    f = f.strip()
                    if f:
                        all_files.setdefault(f, []).append(agent_id)

            plan_summaries.append(
                f"### {board.agent_name} ({agent_id})\n"
                + "\n".join(tasks_desc)
            )

        # Detect obvious file conflicts locally (no LLM needed)
        conflicts = {
            f: agents for f, agents in all_files.items()
            if len(agents) > 1
        }

        # Build project requirements for coverage check
        req_summary = []
        for tid, task in self.task_board.global_tasks.items():
            req_summary.append(f"- [{tid}] {task.description}")

        prompt = (
            "You are the AA (Acceptance Authority) reviewing agent plans.\n\n"
            "## Project Requirements\n\n"
            + "\n".join(req_summary)
            + "\n\n## Agent Plans\n\n"
            + "\n\n".join(plan_summaries)
            + "\n\n"
        )

        if conflicts:
            conflict_lines = [
                f"- {f}: {', '.join(agents)}"
                for f, agents in conflicts.items()
            ]
            prompt += (
                "## File Conflicts Detected\n\n"
                + "\n".join(conflict_lines)
                + "\n\n"
            )

        # Reference materials context for AA review
        refs_index = os.path.join(
            self._shared_dir, "references", "_index.md"
        )
        if os.path.isfile(refs_index):
            try:
                with open(refs_index, encoding="utf-8") as f:
                    index_content = f.read()
                prompt += (
                    "## User Reference Materials\n\n"
                    "The user uploaded the following reference files. "
                    "Verify that agent plans account for requirements "
                    "and constraints from these documents.\n\n"
                    f"{index_content}\n\n"
                )
            except OSError:
                pass

        proto_dir = os.path.join(self._shared_dir, "prototypes")
        if os.path.isdir(proto_dir):
            proto_files = [
                f for f in os.listdir(proto_dir) if f.endswith(".md")
            ]
            if proto_files:
                proto_parts = []
                for pf in proto_files[:5]:
                    try:
                        with open(
                            os.path.join(proto_dir, pf), encoding="utf-8"
                        ) as f:
                            proto_parts.append(f.read()[:2000])
                    except OSError:
                        pass
                if proto_parts:
                    prompt += (
                        "## Design Prototypes\n\n"
                        "UI/UX prototypes from the requirement phase. "
                        "Verify that frontend/UI agent plans align with "
                        "these designs.\n\n"
                        + "\n\n---\n\n".join(proto_parts)
                        + "\n\n"
                    )

        prompt += (
            "## Review Criteria\n\n"
            "1. Every requirement must be covered by at least one agent's subtasks\n"
            "2. File conflicts (same file modified by multiple agents) should be minimized\n"
            "3. Cross-agent dependencies should be reasonable\n"
            "4. Plans should be consistent with user reference documents and design prototypes\n\n"
            "## Output Format\n\n"
            "```json\n"
            "{\n"
            '  "approved": true/false,\n'
            '  "coverage_gaps": ["REQ-xxx not covered by any agent"],\n'
            '  "file_conflicts": ["file.py claimed by agent-a and agent-b"],\n'
            '  "suggestions": ["Agent-a should handle X instead of Y"]\n'
            "}\n"
            "```\n"
        )

        cmd_parts = [
            "claude",
            "--print",
            "--output-format", "text",
            "--max-turns", "3",
            "--dangerously-skip-permissions",
        ]
        model = llm_config.get("model", "")
        if model:
            cmd_parts.extend(["--model", model])

        env = {**os.environ}
        if llm_config.get("anthropic_api_key"):
            env["ANTHROPIC_API_KEY"] = llm_config["anthropic_api_key"]
        if llm_config.get("anthropic_base_url"):
            env["ANTHROPIC_BASE_URL"] = llm_config["anthropic_base_url"]

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd_parts,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.workspace.repo_dir,
                env=env,
            )
            proc.stdin.write(prompt.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()
            stdout, _ = await proc.communicate()
            output = stdout.decode("utf-8", errors="replace")

            review = self._parse_plan_output(output)
            approved = review.get("approved", True)
            feedback_parts = (
                review.get("coverage_gaps", [])
                + review.get("file_conflicts", [])
                + review.get("suggestions", [])
            )
            feedback = "\n".join(f"- {f}" for f in feedback_parts)

            logger.info(
                "AA Review: approved=%s, gaps=%d, conflicts=%d",
                approved,
                len(review.get("coverage_gaps", [])),
                len(review.get("file_conflicts", [])),
            )
            return approved, feedback

        except Exception as exc:
            logger.warning("AA review failed: %s, auto-approving", exc)
            return True, ""

    # ------------------------------------------------------------------
    # Phase D: Smart Merge
    # ------------------------------------------------------------------

    # Max attempts per branch (1 merge agent try + 1 agent fix + retry)
    _MAX_MERGE_ATTEMPTS = 2

    async def _smart_merge(
        self, llm_config: dict, round_num: int,
    ) -> MergeResult:
        """Merge all agent branches with intelligent conflict resolution.

        Strategy:
        1. Try octopus merge (fast path).
        2. On failure, merge branches sequentially.
        3. On per-branch conflict:
           a. Run Merge Agent (Claude Code CLI) to resolve in-place.
           b. If Merge Agent fails, ask the responsible Agent to fix
              its code, then retry the merge for that branch.

        Returns:
            MergeResult with merged/conflicted branch details.
        """
        from .workspace_manager import MergeResult

        result = MergeResult()
        branches = self.workspace.get_branches()

        if not branches:
            result.success = True
            return result

        self.workspace.checkout_main()

        # ── Fast path: octopus merge ──
        initial = self.workspace.merge_all()
        if initial.success:
            return initial

        # ── Sequential merge with conflict resolution ──
        log_parts: list[str] = []

        for branch in branches:
            merged = False

            for attempt in range(1, self._MAX_MERGE_ATTEMPTS + 1):
                success, conflicts = self.workspace.merge_branch(branch)

                if success:
                    result.merged_branches.append(branch)
                    log_parts.append(f"OK: {branch}")
                    merged = True
                    break

                # ── Conflict detected ──
                agent_id = self.workspace.get_agent_for_branch(branch)
                conflict_info = self.workspace.get_conflict_details(branch)

                self.sse.on_progress(
                    phase="merging",
                    message=(
                        f"[Round {round_num}] Conflict in {branch}: "
                        f"{len(conflicts)} file(s), "
                        f"attempt {attempt}/{self._MAX_MERGE_ATTEMPTS}"
                    ),
                )

                # ── Attempt A: Merge Agent resolves in-place ──
                logger.info(
                    "Running Merge Agent for %s (%d conflicts)",
                    branch, len(conflicts),
                )
                resolved = await self._run_merge_agent(
                    llm_config, conflict_info
                )

                if resolved:
                    self.workspace.stage_and_commit_merge(
                        f"Merge {branch} (resolved by Merge Agent)"
                    )
                    result.merged_branches.append(branch)
                    log_parts.append(
                        f"OK: {branch} (resolved by Merge Agent)"
                    )
                    merged = True
                    break

                # ── Merge Agent failed → abort merge ──
                self.workspace.abort_merge()

                if attempt >= self._MAX_MERGE_ATTEMPTS:
                    break

                # ── Attempt B: ask responsible Agent to fix ──
                inst = self._agent_instances.get(agent_id)
                if not inst:
                    logger.warning(
                        "Agent %s not running, cannot request fix",
                        agent_id,
                    )
                    break

                self.sse.on_progress(
                    phase="merging",
                    message=(
                        f"[Round {round_num}] Asking {agent_id} "
                        f"to fix conflicts..."
                    ),
                )
                fixed = await self._request_agent_fix(
                    agent_id, inst, conflict_info, llm_config
                )
                if not fixed:
                    logger.warning(
                        "Agent %s could not fix conflicts", agent_id
                    )
                    break
                # Agent committed a fix — loop retries merge_branch()

            if not merged:
                result.conflict_branches.append(branch)
                result.conflict_files.extend(conflicts)
                log_parts.append(
                    f"CONFLICT: {branch} ({len(conflicts)} files)"
                )

        result.merge_log = "\n".join(log_parts)
        result.success = len(result.merged_branches) > 0
        logger.info(
            "Smart merge: %d merged, %d conflicted",
            len(result.merged_branches),
            len(result.conflict_branches),
        )
        return result

    async def _run_merge_agent(
        self, llm_config: dict, conflict: "ConflictInfo",
    ) -> bool:
        """Run Claude Code CLI to resolve merge conflicts in-place.

        The repo is in a merge-conflict state with conflict markers in
        files. Claude Code reads and edits the files to resolve them.

        Args:
            llm_config: LLM credentials for Claude Code CLI.
            conflict: ConflictInfo with file paths and contents.

        Returns:
            True if all conflicts were resolved.
        """
        file_list = "\n".join(f"  - {f}" for f in conflict.files)
        prompt = (
            "You are a merge conflict resolver. The current git repository "
            "has merge conflicts from merging branch "
            f"`{conflict.branch}` into `main`.\n\n"
            f"## Conflicting files\n\n{file_list}\n\n"
            "Each file contains standard git conflict markers:\n"
            "```\n<<<<<<< HEAD\n(main version)\n=======\n"
            "(branch version)\n>>>>>>> branch\n```\n\n"
            "## Your task\n\n"
            "1. Read each conflicting file\n"
            "2. Understand the intent from BOTH sides\n"
            "3. Write a resolved version that preserves the best of both\n"
            "4. Remove ALL conflict markers\n"
            "5. After resolving each file, run `git add <file>`\n\n"
            "IMPORTANT:\n"
            "- Do NOT run `git commit` — the orchestrator handles that\n"
            "- Do NOT delete code unless it is truly redundant\n"
            "- When in doubt, keep both changes integrated together\n"
        )

        cmd_parts = [
            "claude",
            "--print",
            "--output-format", "text",
            "--max-turns", "15",
            "--dangerously-skip-permissions",
        ]
        model = llm_config.get("model", "")
        if model:
            cmd_parts.extend(["--model", model])

        env = {**os.environ}
        if llm_config.get("anthropic_api_key"):
            env["ANTHROPIC_API_KEY"] = llm_config["anthropic_api_key"]
        if llm_config.get("anthropic_base_url"):
            env["ANTHROPIC_BASE_URL"] = llm_config["anthropic_base_url"]

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd_parts,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.workspace.repo_dir,
                env=env,
            )
            proc.stdin.write(prompt.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()
            await proc.communicate()

            # Check if conflicts are resolved
            if not self.workspace.has_unresolved_conflicts():
                logger.info(
                    "Merge Agent resolved all conflicts for %s",
                    conflict.branch,
                )
                return True

            logger.warning(
                "Merge Agent did not resolve all conflicts for %s",
                conflict.branch,
            )
            return False

        except asyncio.TimeoutError:
            logger.warning("Merge Agent timed out for %s", conflict.branch)
            return False
        except Exception as exc:
            logger.exception("Merge Agent failed for %s", conflict.branch)
            return False

    async def _request_agent_fix(
        self,
        agent_id: str,
        instance: Any,
        conflict: "ConflictInfo",
        llm_config: dict,
    ) -> bool:
        """Ask a running agent to fix its code to avoid merge conflicts.

        Sends a new A2A task to the agent with conflict context. The
        agent modifies its worktree, commits, and we retry the merge.

        Args:
            agent_id: Agent identifier.
            instance: Running AgentInstance with URL.
            conflict: ConflictInfo with file paths and both-side contents.
            llm_config: LLM config (unused, for future extension).

        Returns:
            True if the agent committed a fix.
        """
        # Build context showing what main has vs what the agent has
        file_context_parts: list[str] = []
        for fpath, content in list(conflict.file_contents.items())[:5]:
            # Content has conflict markers — extract both sides
            file_context_parts.append(
                f"### {fpath}\n\n"
                f"This file has a merge conflict. The content below "
                f"shows the conflict markers. YOUR version is between "
                f"`=======` and `>>>>>>> {conflict.branch}`.\n\n"
                f"```\n{content[:3000]}\n```"
            )

        context = (
            "## Merge Conflict — Fix Required\n\n"
            f"Your branch `{conflict.branch}` conflicts with changes "
            f"already merged into `main`.\n\n"
            f"**Conflicting files:** {', '.join(conflict.files)}\n\n"
            + "\n\n".join(file_context_parts)
            + "\n\n## Your Task\n\n"
            "Modify your versions of these files so they are compatible "
            "with the main branch changes. After fixing:\n"
            "1. `git add` the modified files\n"
            "2. `git commit -m 'fix: resolve merge conflicts'`\n\n"
            "Do NOT change files that don't have conflicts."
        )

        try:
            output = await self.executor.execute_node(
                node_id=f"merge-fix-{agent_id}",
                agent_url=instance.url,
                agent_role=instance.role,
                context=context,
            )
            if output["success"]:
                logger.info(
                    "Agent %s committed a fix for merge conflicts",
                    agent_id,
                )
                return True

            logger.warning(
                "Agent %s failed to fix conflicts: %s",
                agent_id, output.get("error", "")[:200],
            )
            return False
        except Exception as exc:
            logger.exception(
                "Failed to request fix from agent %s", agent_id
            )
            return False

    # ------------------------------------------------------------------
    # Context builder
    # ------------------------------------------------------------------

    def _build_context(
        self,
        node: dict,
        intent: str,
        previous_outputs: list[dict],
    ) -> str:
        """Build task context for an agent.

        Includes: global TaskBoard, agent's own plan, scaffold spec,
        team info, shared directory, previous outputs, and acceptance
        feedback from prior rounds (if any).
        """
        parts: list[str] = []

        requirement = node.get("requirement", "")
        if isinstance(requirement, dict):
            requirement = (
                requirement.get("description")
                or requirement.get("notes")
                or str(requirement)
            )

        parts.append(f"## User Requirement\n\n{intent}")

        if requirement and requirement != intent:
            parts.append(f"## Your Specific Task\n\n{requirement}")

        # --- Global TaskBoard: project-wide visibility ---
        try:
            board_summary = self.task_board.to_summary()
            if board_summary:
                parts.append(
                    f"## Project Task Board (Global)\n\n{board_summary}"
                )
        except Exception:
            pass

        # --- Agent's own approved plan ---
        agent_ids = (
            node.get("assigned_agent_ids")
            or node.get("agent_ids")
            or []
        )
        agent_id = agent_ids[0] if agent_ids else ""
        meta = node.get("metadata") or {}
        is_subtask = meta.get("is_subtask", False)

        if agent_id and agent_id in self.task_board.agent_boards:
            agent_board = self.task_board.agent_boards[agent_id]
            if is_subtask:
                # Subtask-driven execution: show plan for context,
                # but emphasize this specific subtask only.
                files_hint = meta.get("files", "")
                parts.append(
                    "## Your Full Plan (for context)\n\n"
                    f"{agent_board.to_summary()}\n\n"
                    "## Current Subtask\n\n"
                    f"You are executing **this subtask only**: "
                    f"{requirement}\n"
                    + (
                        f"\nTarget files: {files_hint}\n"
                        if files_hint else ""
                    )
                    + "\nComplete this subtask, commit your changes, "
                    "then stop. Do NOT work on other subtasks."
                )
            else:
                parts.append(
                    "## Your Execution Plan (AA Approved)\n\n"
                    f"{agent_board.to_summary()}\n\n"
                    "Follow this plan step by step. "
                    "Focus only on YOUR assigned files and tasks."
                )

        # --- Team members (A2A endpoints) ---
        if self._agent_instances:
            team_lines = []
            for aid, inst in self._agent_instances.items():
                if aid != agent_id:
                    team_lines.append(
                        f"- **{inst.role}** ({aid}): {inst.url}"
                    )
            if team_lines:
                parts.append(
                    "## Team Members\n\n"
                    "Other agents working on this project:\n"
                    + "\n".join(team_lines)
                )

        # --- Shared directory for inter-agent communication ---
        shared_sections = [
            "## Shared Directory\n",
            f"- API contracts / schemas: `{self._shared_dir}/contracts/`",
            f"- Messages to other agents: `{self._shared_dir}/messages/`",
        ]

        # Reference materials (user-uploaded files)
        refs_index = os.path.join(
            self._shared_dir, "references", "_index.md"
        )
        if os.path.isfile(refs_index):
            shared_sections.append(
                f"- **User reference files**: `{self._shared_dir}/references/`\n"
                f"  Read `{refs_index}` for the full list of user-uploaded "
                "documents. These contain the user's original requirements, "
                "specifications, or reference materials."
            )

        # Design prototypes
        proto_dir = os.path.join(self._shared_dir, "prototypes")
        if os.path.isdir(proto_dir) and os.listdir(proto_dir):
            shared_sections.append(
                f"- **Design prototypes**: `{proto_dir}/`\n"
                "  Contains UI/UX prototypes generated during the "
                "requirement phase. Review these for visual design "
                "guidance and layout specifications."
            )

        shared_sections.append(
            "\nIf you define APIs that other agents will consume, write the "
            "schema to the contracts directory. Check this directory for "
            "schemas published by other agents."
        )
        parts.append("\n".join(shared_sections))

        # Acceptance feedback from previous round
        # v128 主线 2: prefer structured action_items per agent over flat
        # recommendations text. action_items has shape:
        #   {"frontend":[...], "backend":[...], "<agent_id>":[...]}
        # each item: {req, type, detail, affected_files, owner_enum,
        #             owner_agent}
        # Round 461/491/335 dump 验证 action_items 比 recommendations
        # 更精确:绑定到具体 agent + req + 文件路径,LLM 可直接定位。
        action_items = self.config.get("_action_items_for_fix") or {}
        my_items: list = []
        if isinstance(action_items, dict) and agent_id:
            # Combine items targeted at this agent_id + role bucket.
            # owner_enum is "frontend"/"backend"/"shared_contract"/...
            my_role = self._agent_id_to_role(agent_id) if hasattr(
                self, "_agent_id_to_role"
            ) else ""
            for k, v in action_items.items():
                if not isinstance(v, list):
                    continue
                if k == agent_id:
                    my_items.extend(v)
                elif k in (my_role, "collaborative", "fullstack"):
                    my_items.extend(v)

        if my_items:
            lines = [
                "## Feedback from Previous Round (Structured)",
                "",
                "Previous round did NOT pass acceptance. The orchestrator "
                "produced **per-agent action items** with root cause + "
                "affected files. You MUST address each item below by "
                "editing the listed files.",
                "",
            ]
            for i, it in enumerate(my_items[:20], 1):
                if not isinstance(it, dict):
                    continue
                req = it.get("req") or "(no-req)"
                t = it.get("type") or "issue"
                detail = (it.get("detail") or "").strip()
                files = it.get("affected_files") or []
                lines.append(f"### {i}. [{req}] {t}")
                if detail:
                    lines.append(f"**Root cause / detail**: {detail}")
                if files:
                    lines.append(
                        f"**Affected files**: {', '.join(files[:5])}"
                    )
                lines.append(
                    "**Action**: Read each affected file, identify the "
                    "specific bug described above, fix it, then verify "
                    "the change addresses the root cause (not just "
                    "the symptom)."
                )
                lines.append("")
            parts.append("\n".join(lines))
        else:
            # Fallback to flat recommendations list when action_items
            # is unavailable (e.g. acceptance failed before producing
            # structured items, or this agent has no targeted items).
            feedback = self.config.get("acceptance_feedback")
            if feedback:
                parts.append(
                    "## Feedback from Previous Round\n\n"
                    "The previous execution round did NOT pass acceptance. "
                    "You MUST address the following issues:\n\n"
                    + (
                        "\n".join(f"- {f}" for f in feedback)
                        if isinstance(feedback, list)
                        else str(feedback)
                    )
                )

        # Show existing workspace files in incremental rounds
        if self.config.get("_incremental_round"):
            file_list = self._get_workspace_file_list()
            if file_list:
                parts.append(
                    "## 已有代码（来自上一轮）\n\n"
                    "以下文件已存在于工作空间，你需要在此基础上修复，"
                    "不要从头重写：\n"
                    + file_list
                )

        # Prior outputs (scaffold spec + agent summaries)
        if previous_outputs:
            arch_spec = None
            context_lines = []

            for out in previous_outputs:
                if not out.get("success"):
                    continue

                if out.get("agent_role") == "scaffold" and out.get("output_text"):
                    arch_spec = out["output_text"]
                    continue

                if out.get("output_text"):
                    summary = out["output_text"][:2000]
                    context_lines.append(
                        f"- **{out.get('agent_role', '?')}** "
                        f"(node {out.get('node_id', '?')}): {summary}"
                    )

            if arch_spec:
                parts.append(
                    "## Project Specification\n\n"
                    "The following specification was produced by the "
                    "project planner. You MUST follow it exactly — "
                    "produce only the parts assigned to your role, "
                    "and follow the collaboration conventions.\n\n"
                    + arch_spec
                )

            if context_lines:
                parts.append(
                    "## Previous Agent Outputs\n\n"
                    + "\n".join(context_lines)
                )

        return "\n\n".join(parts)

    # ------------------------------------------------------------------
    # Phase D.4: Post-merge — pull from each agent's local clone
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Phase D.5: Collect Agent Service URLs
    # ------------------------------------------------------------------

    def _collect_raw_manifests(self) -> list[dict]:
        """Find and read all startup manifest files without parsing structure.

        Returns raw file content so acceptance agents can interpret any
        format.  No JSON schema validation — the LLM handles that.

        Returns:
            List of dicts with ``path`` and ``content`` keys.
        """
        import glob as _glob

        results: list[dict] = []
        seen_paths: set[str] = set()

        # 1. /workspace/shared/startup_*.json (per-agent fragments)
        for fpath in sorted(_glob.glob(
            os.path.join(self._shared_dir, "startup_*.json"),
        )):
            if fpath not in seen_paths:
                seen_paths.add(fpath)
                try:
                    with open(fpath, encoding="utf-8") as f:
                        results.append({"path": fpath, "content": f.read()})
                except OSError:
                    pass

        # 2. /shared/startup_*.json (sidecar agent mount fallback)
        if self._sidecar_mode:
            for fpath in sorted(_glob.glob("/shared/startup_*.json")):
                if fpath not in seen_paths:
                    seen_paths.add(fpath)
                    try:
                        with open(fpath, encoding="utf-8") as f:
                            results.append({"path": fpath, "content": f.read()})
                    except OSError:
                        pass

        # 3. startup_manifest.json inside each delivery repo
        delivery_dir = self.workspace.repo_dir
        if delivery_dir:
            for repo_dir in self.workspace.iter_repo_dirs(delivery_dir):
                fpath = os.path.join(repo_dir, "startup_manifest.json")
                if os.path.isfile(fpath) and fpath not in seen_paths:
                    seen_paths.add(fpath)
                    try:
                        with open(fpath, encoding="utf-8") as f:
                            results.append({"path": fpath, "content": f.read()})
                    except OSError:
                        pass

        # 4. Agent workspace manifests (any json with startup in name)
        for clone_id, clone_path in self.workspace._clones.items():
            for candidate in [
                os.path.join(clone_path, "startup_manifest.json"),
                os.path.join(clone_path, "startup.json"),
            ]:
                if os.path.isfile(candidate) and candidate not in seen_paths:
                    seen_paths.add(candidate)
                    try:
                        with open(candidate, encoding="utf-8") as f:
                            results.append({"path": candidate, "content": f.read()})
                    except OSError:
                        pass
            # Also check repo subdirs (multi-repo: clone/frontend/, clone/backend/)
            try:
                for sub in os.listdir(clone_path):
                    sub_path = os.path.join(clone_path, sub)
                    if os.path.isdir(sub_path):
                        for name in ("startup_manifest.json", "startup.json"):
                            candidate = os.path.join(sub_path, name)
                            if os.path.isfile(candidate) and candidate not in seen_paths:
                                seen_paths.add(candidate)
                                try:
                                    with open(candidate, encoding="utf-8") as f:
                                        results.append({"path": candidate, "content": f.read()})
                                except OSError:
                                    pass
            except OSError:
                pass

        logger.info(
            "[RawManifests] Found %d manifest(s): %s",
            len(results), [r["path"] for r in results],
        )
        return results

    async def _collect_agent_service_urls(self) -> str | None:
        """Collect service URLs from Agent manifests and verify liveness.

        Agents have already installed, built, and started their services
        during the /verify skill.  This method reads their manifests to
        discover ports, then health-checks each to confirm they're still
        running.  No install/build/start is performed.

        Returns:
            Primary service URL, or None if no services found alive.
        """
        import glob as _glob

        logger.info(
            "[CollectURLs] sidecar_mode=%s shared_dir=%s exists=%s symlink=%s",
            self._sidecar_mode,
            self._shared_dir,
            os.path.isdir(self._shared_dir),
            os.path.islink(self._shared_dir),
        )
        delivery_dir = self.workspace.repo_dir
        all_services: list[dict] = []
        seen_ports: set[int] = set()

        # Collect manifests from shared dir + delivery sub-repos
        manifest_files: list[str] = []
        fragment_pattern = os.path.join(self._shared_dir, "startup_*.json")
        glob_results = sorted(_glob.glob(fragment_pattern))
        manifest_files.extend(glob_results)
        logger.info(
            "[CollectURLs] glob '%s' → %d file(s): %s",
            fragment_pattern, len(glob_results), glob_results,
        )
        # Also list shared dir for debugging
        try:
            shared_contents = os.listdir(self._shared_dir)
            logger.info(
                "[CollectURLs] /workspace/shared/ contents: %s",
                shared_contents,
            )
        except OSError as e:
            logger.warning("[CollectURLs] Cannot list shared dir: %s", e)
        legacy = os.path.join(self._shared_dir, "startup_manifest.json")
        if os.path.isfile(legacy) and legacy not in manifest_files:
            manifest_files.append(legacy)
        if delivery_dir:
            repo_dirs_found = list(self.workspace.iter_repo_dirs(delivery_dir))
            logger.info(
                "[CollectURLs] delivery_dir=%s, repo_dirs=%s",
                delivery_dir, repo_dirs_found,
            )
            for repo_dir in repo_dirs_found:
                dm = os.path.join(repo_dir, "startup_manifest.json")
                logger.info(
                    "[CollectURLs] checking %s → exists=%s",
                    dm, os.path.isfile(dm),
                )
                if os.path.isfile(dm):
                    manifest_files.append(dm)

        for fpath in manifest_files:
            try:
                with open(fpath, encoding="utf-8") as f:
                    data = json.load(f)
                # Resolve source directory: agent workspace where
                # deps are installed (not /workspace/delivery which
                # is a bare clone without node_modules/venv).
                source_dir = ""
                fname = os.path.basename(fpath)
                if fname.startswith("startup_") and fname.endswith(".json"):
                    agent_id = fname[len("startup_"):-len(".json")]
                    candidate = f"/workspace/agent-{agent_id}"
                    if os.path.isdir(candidate):
                        source_dir = candidate
                for svc in data.get("services", []):
                    port = svc.get("port", 0)
                    if port and port not in seen_ports:
                        if source_dir:
                            svc["_source_dir"] = source_dir
                        all_services.append(svc)
                        seen_ports.add(port)
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning(
                    "[CollectURLs] Failed to parse %s: %s", fpath, exc,
                )

        # Sidecar fallback: also check /shared/ (agent mount point)
        if not all_services and self._sidecar_mode:
            alt_pattern = "/shared/startup_*.json"
            alt_results = sorted(_glob.glob(alt_pattern))
            logger.info(
                "[CollectURLs] Sidecar fallback: /shared/ glob → %d: %s",
                len(alt_results), alt_results,
            )
            for fpath in alt_results:
                try:
                    with open(fpath, encoding="utf-8") as f:
                        data = json.load(f)
                    for svc in data.get("services", []):
                        port = svc.get("port", 0)
                        if port and port not in seen_ports:
                            all_services.append(svc)
                            seen_ports.add(port)
                except (json.JSONDecodeError, OSError):
                    pass

        # Port scan fallback: if still no services, probe common ports
        if not all_services:
            logger.warning(
                "[CollectURLs] No manifests found. "
                "Scanning common ports as fallback..."
            )
            for port in [3000, 5173, 8000, 8004, 8080]:
                try:
                    proc = await asyncio.create_subprocess_exec(
                        "curl", "-sf", "--max-time", "2",
                        f"http://localhost:{port}/",
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    await asyncio.wait_for(proc.communicate(), timeout=5)
                    if proc.returncode == 0:
                        all_services.append({
                            "name": f"port-{port}",
                            "port": port,
                            "health": "/",
                        })
                        logger.info(
                            "[CollectURLs] Port scan found service at %d",
                            port,
                        )
                except Exception:
                    pass

        if not all_services:
            logger.warning("[CollectURLs] No services found (manifests + port scan)")
            return None

        logger.info(
            "[CollectURLs] Found %d service(s): %s",
            len(all_services),
            [(s.get("name"), s.get("port")) for s in all_services],
        )

        # Health-check each service.  If a service is not responding,
        # try to start it from the manifest (Agent process may have
        # died after push/clone).
        primary_url = None
        healthy: list[dict] = []
        for svc in all_services:
            name = svc.get("name", "service")
            port = svc.get("port", 0)
            health = svc.get("health", "/")
            start_cmd = svc.get("start", "")
            install_cmd = svc.get("install", "")
            cwd = svc.get("cwd", "")
            url = f"http://localhost:{port}{health}"

            alive = False
            try:
                proc = await asyncio.create_subprocess_exec(
                    "curl", "-sf", "--max-time", "3", url,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                await asyncio.wait_for(proc.communicate(), timeout=10)
                alive = proc.returncode == 0
            except Exception:
                pass

            # If not alive, try to start from manifest.
            # Use the agent workspace (where deps are installed),
            # NOT /workspace/delivery (bare clone without deps).
            if not alive and start_cmd:
                base_dir = svc.get(
                    "_source_dir", "/workspace/delivery",
                )
                cwd_rel = cwd or "."
                if os.path.isabs(cwd_rel):
                    work_dir = cwd_rel
                else:
                    work_dir = os.path.join(base_dir, cwd_rel)
                if not os.path.isdir(work_dir):
                    # Fallback: scan base_dir subdirectories
                    try:
                        for sub in os.listdir(base_dir):
                            candidate = os.path.join(base_dir, sub)
                            if os.path.isdir(candidate):
                                work_dir = candidate
                                break
                    except OSError:
                        pass

                logger.info(
                    "[CollectURLs] %s not alive, starting: %s (cwd=%s)",
                    name, start_cmd[:100], work_dir,
                )

                # Install deps if specified
                if install_cmd:
                    try:
                        inst = await asyncio.create_subprocess_shell(
                            install_cmd,
                            cwd=work_dir,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                        )
                        await asyncio.wait_for(
                            inst.communicate(), timeout=120,
                        )
                    except Exception as exc:
                        logger.warning(
                            "[CollectURLs] %s install failed: %s",
                            name, exc,
                        )

                # Start service in background.
                # Inject PORT env and append --port for Vite/Next
                # so the service binds to the manifest-declared port.
                port_cmd = start_cmd
                if any(
                    kw in start_cmd
                    for kw in ("vite", "next dev", "npm run dev")
                ) and f"--port" not in start_cmd:
                    port_cmd = f"{start_cmd} --port {port}"
                try:
                    await asyncio.create_subprocess_shell(
                        f"PORT={port} nohup {port_cmd} "
                        f"> /tmp/svc-{name}.log 2>&1 &",
                        cwd=work_dir,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    await asyncio.sleep(3)  # wait for startup

                    # Re-check health
                    proc = await asyncio.create_subprocess_exec(
                        "curl", "-sf", "--max-time", "5", url,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    await asyncio.wait_for(
                        proc.communicate(), timeout=10,
                    )
                    alive = proc.returncode == 0
                    if alive:
                        logger.info(
                            "[CollectURLs] %s started successfully "
                            "at port %d", name, port,
                        )
                    else:
                        logger.warning(
                            "[CollectURLs] %s started but health "
                            "check failed at %s", name, url,
                        )
                except Exception as exc:
                    logger.warning(
                        "[CollectURLs] %s start failed: %s",
                        name, exc,
                    )

            if alive:
                logger.info(
                    "[CollectURLs] %s alive at port %d", name, port,
                )
                svc_url = f"http://localhost:{port}"
                # v103 #3: include port so PreCheck can detect drift
                # (declared port in consensus vs actual alive port).
                healthy.append({
                    "name": name, "port": port, "url": svc_url,
                })
                if primary_url is None:
                    primary_url = svc_url
            else:
                logger.warning(
                    "[CollectURLs] %s not responding at %s",
                    name, url,
                )

        self._healthy_services = healthy
        if primary_url:
            self.sse.on_progress(
                phase="self_test",
                message=(
                    f"Agent 服务检测: {len(healthy)}/{len(all_services)} "
                    f"alive — {primary_url}"
                ),
            )
        else:
            self.sse.on_progress(
                phase="self_test",
                message="未检测到运行中的 Agent 服务",
            )
        return primary_url

    # ------------------------------------------------------------------
    # Legacy: _start_services (kept for backward compat)
    # ------------------------------------------------------------------

    async def _start_services(self) -> tuple[str | None, str]:
        """Start services deterministically from startup manifests.

        Reads manifest files written by agents (both the legacy single
        ``startup_manifest.json`` and per-agent ``startup_*.json``
        fragments), merges their services arrays, then executes
        install/build/start commands in order and health-checks each.

        Returns:
            Tuple of (service_url, error_message).  error_message is
            empty on success.
        """
        import glob as _glob

        # Collect manifests from: delivery dir, shared dir, agent fragments
        all_services: list[dict] = []
        seen_names: set[str] = set()
        seen_ports: set[int] = set()

        delivery_dir = self.workspace.repo_dir
        manifest_candidates: list[str] = []

        # 1. Manifests in delivery dir (root + sub-repo dirs)
        if delivery_dir:
            _dm = os.path.join(delivery_dir, "startup_manifest.json")
            if os.path.isfile(_dm):
                manifest_candidates.append(_dm)
            # Multi-repo: search each sub-repo directory
            for repo_dir in self.workspace.iter_repo_dirs(delivery_dir):
                if repo_dir == delivery_dir:
                    continue  # already checked above
                _dm = os.path.join(repo_dir, "startup_manifest.json")
                if os.path.isfile(_dm):
                    manifest_candidates.append(_dm)

        # 2. Per-agent fragments in shared dir
        fragment_pattern = os.path.join(self._shared_dir, "startup_*.json")
        manifest_candidates.extend(sorted(_glob.glob(fragment_pattern)))

        # 3. Legacy single manifest in shared dir
        manifest_path = os.path.join(
            self._shared_dir, "startup_manifest.json",
        )
        if os.path.isfile(manifest_path):
            manifest_candidates.append(manifest_path)

        # Deduplicate by realpath
        fragment_files: list[str] = []
        _seen_paths: set[str] = set()
        for fp in manifest_candidates:
            rp = os.path.realpath(fp)
            if rp not in _seen_paths:
                _seen_paths.add(rp)
                fragment_files.append(fp)

        for fpath in fragment_files:
            try:
                with open(fpath, encoding="utf-8") as f:
                    data = json.load(f)
                # Track source dir so cwd can be resolved relative to
                # the manifest's location (important for multi-repo).
                # For manifests in /workspace/shared/, cwd is relative
                # to delivery_dir (agents write cwd like "./frontend").
                source_dir = os.path.dirname(fpath)
                if self._shared_dir and source_dir.startswith(
                    self._shared_dir,
                ):
                    source_dir = delivery_dir or source_dir
                for svc in data.get("services", []):
                    name = svc.get("name", "")
                    port = svc.get("port", 0)
                    # Deduplicate by name AND port — two agents may
                    # define the same service under different names.
                    if name in seen_names:
                        continue
                    if port and port in seen_ports:
                        logger.info(
                            "Skipping duplicate service '%s' "
                            "(port %d already claimed)", name, port,
                        )
                        continue
                    if name:
                        svc["_source_dir"] = source_dir
                        all_services.append(svc)
                        seen_names.add(name)
                        if port:
                            seen_ports.add(port)
                # Backward-compat: flat format
                if not data.get("services") and data.get("service_url"):
                    logger.info(
                        "Flat manifest %s: returning service_url %s",
                        os.path.basename(fpath), data["service_url"],
                    )
                    return data["service_url"], ""
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning(
                    "Failed to parse %s: %s",
                    os.path.basename(fpath), exc,
                )

        if not all_services:
            logger.info("No services found in any startup manifest")
            return None, "No startup manifest files with services found"

        logger.info(
            "Merged %d service(s) from %d manifest(s): %s",
            len(all_services), len(fragment_files),
            [s.get("name") for s in all_services],
        )

        # Write merged manifest for reference
        merged = {"services": all_services}
        try:
            with open(manifest_path, "w", encoding="utf-8") as f:
                json.dump(merged, f, indent=2)
        except OSError:
            pass

        services = all_services

        delivery_dir = self.workspace.repo_dir
        primary_url = None
        healthy_services: list[dict] = []  # all healthy {name, url}
        env = {
            **os.environ,
            "NPM_CONFIG_REGISTRY": "https://registry.npmmirror.com",
            "PIP_INDEX_URL": (
                "https://pypi.tuna.tsinghua.edu.cn/simple"
            ),
        }

        _errors: list[str] = []

        for svc in services:
            name = svc.get("name", "service")
            cwd_rel = svc.get("cwd", ".")
            # Resolve cwd relative to manifest source dir (multi-repo)
            # or delivery dir (single-repo / shared manifest).
            base_dir = svc.pop("_source_dir", delivery_dir)
            cwd = os.path.join(base_dir, cwd_rel)
            if not os.path.isdir(cwd):
                _errors.append(
                    f"Service '{name}': cwd '{cwd_rel}' not found"
                )
                logger.warning(
                    "[StartService] cwd %s not found, skipping %s",
                    cwd, name,
                )
                continue

            self.sse.on_progress(
                phase="self_test",
                message=f"启动服务: {name}...",
            )

            # ── Install ─────────────────────────────────────────
            install_cmd = svc.get("install")
            if install_cmd:
                logger.info(
                    "[StartService] %s: install → %s", name, install_cmd,
                )
                try:
                    proc = await asyncio.create_subprocess_shell(
                        install_cmd,
                        cwd=cwd, env=env,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    stdout, stderr = await asyncio.wait_for(
                        proc.communicate(), timeout=180,
                    )
                    if proc.returncode != 0:
                        err = stderr.decode(
                            "utf-8", errors="replace",
                        )[:300]
                        out = stdout.decode(
                            "utf-8", errors="replace",
                        )[:300]
                        combined = (err + "\n" + out).strip()
                        _errors.append(
                            f"Service '{name}' install failed "
                            f"(rc={proc.returncode}):\n{combined}"
                        )
                        logger.warning(
                            "[StartService] %s install failed (rc=%d), "
                            "skipping: %s",
                            name, proc.returncode, combined,
                        )
                        continue  # Can't build/start without deps
                except asyncio.TimeoutError:
                    _errors.append(
                        f"Service '{name}' install timed out (180s)"
                    )
                    logger.warning(
                        "[StartService] %s install timed out, skipping",
                        name,
                    )
                    continue
                except Exception as exc:
                    _errors.append(
                        f"Service '{name}' install error: {exc}"
                    )
                    logger.warning(
                        "[StartService] %s install error, skipping: %s",
                        name, exc,
                    )
                    continue

            # ── Build (optional) ─────────────────────────────────
            build_cmd = svc.get("build")
            if build_cmd:
                logger.info(
                    "[StartService] %s: build → %s", name, build_cmd,
                )
                try:
                    proc = await asyncio.create_subprocess_shell(
                        build_cmd,
                        cwd=cwd, env=env,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    stdout, stderr = await asyncio.wait_for(
                        proc.communicate(), timeout=120,
                    )
                    if proc.returncode != 0:
                        err = stderr.decode(
                            "utf-8", errors="replace",
                        )[:300]
                        out = stdout.decode(
                            "utf-8", errors="replace",
                        )[:300]
                        combined = (err + "\n" + out).strip()
                        _errors.append(
                            f"Service '{name}' build failed "
                            f"(rc={proc.returncode}):\n{combined}"
                        )
                        logger.warning(
                            "[StartService] %s build failed (rc=%d), "
                            "skipping start: %s",
                            name, proc.returncode, combined,
                        )
                        continue  # Don't start a broken build
                except asyncio.TimeoutError:
                    _errors.append(
                        f"Service '{name}' build timed out (120s)"
                    )
                    logger.warning(
                        "[StartService] %s build timed out, skipping start",
                        name,
                    )
                    continue
                except Exception as exc:
                    _errors.append(
                        f"Service '{name}' build error: {exc}"
                    )
                    logger.warning(
                        "[StartService] %s build error, skipping start: %s",
                        name, exc,
                    )
                    continue

            # ── Start (background) ───────────────────────────────
            start_cmd = svc.get("start")
            port = svc.get("port", 0)
            health = svc.get("health", "/")
            if not start_cmd or not port:
                logger.warning(
                    "[StartService] %s: missing start or port", name,
                )
                continue

            # D1: prefer production build over dev server for
            # acceptance. Vite 504 Outdated Optimize Dep crashed R2
            # validation because dev server state (node_modules/.vite)
            # drifted after fix rounds. If the command looks like a
            # dev launcher and a production variant is plausible, warn
            # so the agent owner can switch to build+serve.
            _dev_hints = (
                "npm run dev", "yarn dev", "pnpm dev",
                "vite", "next dev", "nest start --watch",
            )
            if any(
                _h in (start_cmd or "").lower() for _h in _dev_hints
            ):
                logger.warning(
                    "[StartService] %s: start command '%s' looks like "
                    "a dev server; acceptance works best against "
                    "production build artifacts (npm run build + "
                    "serve dist, etc.) to avoid dev-only cache "
                    "drift bugs (Vite 504 etc.).",
                    name, start_cmd[:80],
                )

            # ── Kill stale processes on port before starting ────
            try:
                await asyncio.create_subprocess_shell(
                    f"fuser -k {port}/tcp 2>/dev/null || true",
                )
                await asyncio.sleep(0.5)
            except Exception:
                pass

            logger.info(
                "[StartService] %s: start → %s (port %d, cwd=%s)",
                name, start_cmd, port, cwd,
            )
            _svc_log = f"/tmp/svc-{name}.log"
            try:
                # stdbuf -oL -eL forces line-buffering so that services
                # that crash seconds after startup still flush their
                # final stderr to the log file (Node.js default is
                # block-buffered stderr; v97 round 38a0833b backend
                # agent spent 10+ min debugging "server exits
                # immediately" because the crash reason never hit the
                # log file).  Language-agnostic.
                await asyncio.create_subprocess_shell(
                    f"stdbuf -oL -eL nohup {start_cmd} "
                    f"> {_svc_log} 2>&1 &",
                    cwd=cwd, env=env,
                )
                # Brief wait then check if process actually started
                await asyncio.sleep(3)
                _check = await asyncio.create_subprocess_shell(
                    f"cat {_svc_log} 2>/dev/null | tail -10",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                _out, _ = await _check.communicate()
                _early_log = _out.decode("utf-8", errors="replace")[:300]
                if _early_log.strip():
                    logger.info(
                        "[StartService] %s early output: %s",
                        name, _early_log.strip(),
                    )
            except Exception as exc:
                logger.warning(
                    "[StartService] %s start error: %s", name, exc,
                )
                continue

            # ── Health check (declared path only, no fallback) ──
            url = f"http://localhost:{port}{health}"
            ok = False
            for attempt in range(8):
                await asyncio.sleep(2)
                try:
                    proc = await asyncio.create_subprocess_exec(
                        "curl", "-sf", "--max-time", "3", url,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    stdout_data, _ = await asyncio.wait_for(
                        proc.communicate(), timeout=10,
                    )
                    if proc.returncode == 0:
                        ok = True
                        break
                except Exception:
                    pass

            if ok:
                logger.info(
                    "[StartService] %s: healthy at %s", name, url,
                )
                svc_url = f"http://localhost:{port}"
                # v103 #3: include port so PreCheck can detect drift
                # (declared port in consensus vs actual alive port).
                healthy_services.append({
                    "name": name, "port": port, "url": svc_url,
                })
                if primary_url is None:
                    primary_url = svc_url
            else:
                # Capture startup log for error feedback
                try:
                    log_proc = await asyncio.create_subprocess_shell(
                        f"tail -30 /tmp/svc-{name}.log 2>/dev/null",
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    log_out, _ = await log_proc.communicate()
                    svc_log = log_out.decode(
                        "utf-8", errors="replace",
                    )[:1000]
                except Exception:
                    svc_log = ""
                _errors.append(
                    f"Service '{name}' health check failed at {url}."
                    + (f"\nLog:\n{svc_log}" if svc_log else "")
                )
                logger.warning(
                    "[StartService] %s: health check failed at %s\n"
                    "Service log:\n%s",
                    name, url, svc_log[:500] if svc_log else "(empty)",
                )

        # ── Post-startup smoke test: curl business endpoints ────
        # Test common API paths to catch routing issues early.
        if primary_url:
            _smoke_fails: list[str] = []
            _smoke_paths = set()
            # Read API contracts if available
            _contract_endpoints: list[str] = []
            contracts_dir = os.path.join(
                self._shared_dir, "contracts",
            )
            for cfile in ("api_contract.json", "api.json"):
                cpath = os.path.join(contracts_dir, cfile)
                if os.path.isfile(cpath):
                    try:
                        with open(cpath) as _cf:
                            cdata = json.load(_cf)
                        for ep in cdata if isinstance(cdata, list) else cdata.get("endpoints", []):
                            path = ep.get("path", "") if isinstance(ep, dict) else str(ep)
                            if path:
                                _contract_endpoints.append(path)
                    except Exception:
                        pass
                    break

            for svc in services:
                _p = svc.get("port", 0)
                _h = svc.get("health", "/")
                # Always test health endpoint
                _smoke_paths.add(f"http://localhost:{_p}{_h}")
                # Test contract endpoints on backend port
                for ep in _contract_endpoints:
                    _smoke_paths.add(f"http://localhost:{_p}{ep}")
            for sp in _smoke_paths:
                try:
                    proc = await asyncio.create_subprocess_exec(
                        "curl", "-sf", "--max-time", "3", sp,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    await asyncio.wait_for(proc.communicate(), timeout=10)
                    status = "OK" if proc.returncode == 0 else "FAIL"
                    logger.info("[SmokeTest] %s → %s", sp, status)
                    if proc.returncode != 0:
                        _smoke_fails.append(sp)
                except Exception:
                    _smoke_fails.append(sp)
            if _smoke_fails:
                logger.warning(
                    "[SmokeTest] %d endpoint(s) failed: %s",
                    len(_smoke_fails), _smoke_fails,
                )
                _errors.append(
                    f"Smoke test: {len(_smoke_fails)} endpoint(s) "
                    f"returned errors: {', '.join(_smoke_fails[:5])}"
                )

            self._healthy_services = healthy_services
            self.sse.on_progress(
                phase="self_test",
                message=f"服务启动成功: {primary_url}",
            )
            return primary_url, ""

        error_msg = "\n\n".join(_errors) if _errors else "No service started"
        self.sse.on_progress(
            phase="self_test",
            message="服务启动失败",
        )
        return None, error_msg

    # ------------------------------------------------------------------
    # Phase D.5 (fallback): LLM Self-Test
    # ------------------------------------------------------------------

    async def _run_self_test(self, llm_config: dict) -> str | None:
        """Run self-test in the delivery directory.

        Uses the already-cloned ``/workspace/delivery/`` directory
        (same directory acceptance will use) so that running services
        and code fixes persist across phases without re-cloning.

        Runs Claude Code CLI (using the acceptance model) to install
        deps, start the service, fix issues, and verify it works.
        Also writes a startup manifest to ``/workspace/shared/``.

        Args:
            llm_config (`dict`):
                LLM configuration dict (agent model).

        Returns:
            `str | None`:
                Service URL string if self-test passed, None otherwise.
        """
        self.sse.on_progress(
            phase="self_test",
            message="自测：启动服务并验证...",
        )

        # Use the already-cloned delivery dir (no separate clone needed)
        delivery_dir = self.workspace.repo_dir
        if not delivery_dir or not os.path.isdir(delivery_dir):
            logger.warning("Self-test: delivery dir not ready: %s", delivery_dir)
            return None

        # Use acceptance model (stronger) for self-test
        cli_config = dict(llm_config)
        acceptance_cfg = self.config.get("acceptance_llm_config", {})
        if acceptance_cfg.get("anthropic_api_key"):
            cli_config.update(acceptance_cfg)
        cli_config["disable_thinking"] = True

        prompt = self._build_self_test_prompt()

        # Run Claude Code CLI via unified runner
        from claude_runner import ClaudeRunner
        cli_runner = ClaudeRunner(sse=self.sse)

        try:
            result = await cli_runner.run(
                prompt,
                cwd=delivery_dir,
                model=cli_config.get("model", ""),
                max_turns=0, idle_timeout=300,
                api_key=cli_config.get("anthropic_api_key", ""),
                base_url=cli_config.get("anthropic_base_url", ""),
                phase="self-test",
                disable_thinking=cli_config.get("disable_thinking", False),
            )
            output_text = result.text

            # Circuit breaker retry: loop → restart with context
            if result.loop_detected:
                logger.warning(
                    "Self-test loop detected (%s), retrying",
                    result.loop_reason,
                )
                self.sse.on_progress(
                    phase="self_test",
                    message=f"检测到循环: {result.loop_reason}，换策略重试...",
                )
                retry_prompt = (
                    prompt
                    + "\n\n⚠️ PREVIOUS ATTEMPT got stuck in a loop:\n"
                    + (output_text or "")[-300:]
                    + "\n\nUse a COMPLETELY DIFFERENT approach. "
                    "For example, if npm/vite failed, try serving "
                    "files directly with `python3 -m http.server`.\n"
                )
                result = await cli_runner.run(
                    retry_prompt,
                    cwd=delivery_dir,
                    model=cli_config.get("model", ""),
                    max_turns=0, idle_timeout=300,
                    api_key=cli_config.get("anthropic_api_key", ""),
                    base_url=cli_config.get("anthropic_base_url", ""),
                    phase="self-test-retry",
                    disable_thinking=cli_config.get("disable_thinking", False),
                )
                output_text = result.text
        except Exception as exc:
            logger.warning("Self-test CLI failed: %s", exc)
            self.sse.on_progress(
                phase="self_test", message="自测失败，回退至标准验收",
            )
            return None

        service_url = self._parse_self_test_url(output_text)
        if service_url:
            logger.info("Self-test PASSED, service_url=%s", service_url)
            self.sse.on_progress(
                phase="self_test",
                message=f"自测通过，服务运行于 {service_url}",
            )
        else:
            reason = self._parse_self_test_failure(output_text)
            logger.warning("Self-test FAILED: %s", reason[:200])
            self.sse.on_progress(
                phase="self_test",
                message=f"自测失败: {reason[:100]}，回退至标准验收",
            )
        return service_url

    def _build_self_test_prompt(self) -> str:
        """Build prompt for the self-test agent task.

        The self-test runs in the delivery directory (same directory
        that acceptance will use), so fixes and running services
        persist across phases without re-cloning.
        """
        return (
            "## Self-Test Task\n\n"
            "All agents have finished coding. You must build the "
            "project, start it, and verify it works.\n\n"
            "### Step 0: Read STARTUP.md (MOST IMPORTANT)\n"
            "The development agents wrote startup instructions at:\n"
            "```bash\ncat /workspace/shared/STARTUP.md\n```\n"
            "**If this file exists, follow it exactly** — it tells you "
            "the project type, install commands, start commands, ports, "
            "and environment variables. This is the most reliable source "
            "because the developers who wrote the code wrote this.\n\n"
            "If STARTUP.md does not exist, fall back to auto-detection "
            "in the steps below.\n\n"
            "### Step 1: Pull latest code\n"
            "```bash\ngit pull origin main\n```\n\n"
            "### Step 2: Install dependencies\n"
            "Follow STARTUP.md if available. Otherwise detect and install. "
            "**IMPORTANT**: You are in a China VPC network. "
            "npm default registry is unreachable. Always use:\n"
            "- package.json → `npm install "
            "--registry https://registry.npmmirror.com`\n"
            "- requirements.txt → `pip install "
            "-i https://pypi.tuna.tsinghua.edu.cn/simple "
            "-r requirements.txt`\n"
            "- **Fullstack projects**: install BOTH frontend and backend "
            "dependencies (check subdirectories like `backend/`, "
            "`server/`, `api/`)\n"
            "- Other → install as appropriate\n\n"
            "### Step 3: Write startup manifest FIRST\n"
            "Write the manifest NOW, before starting anything. "
            "You already know the project structure:\n"
            "```bash\n"
            "cat > /workspace/shared/startup_manifest.json << 'EOF'\n"
            '{"services": [\n'
            '  {"name": "frontend", "cwd": "./frontend", '
            '"install": "npm install", "build": "npm run build", '
            '"start": "npx vite --host 0.0.0.0 --port 3000", '
            '"port": 3000, "health": "/"},\n'
            '  {"name": "backend", "cwd": "./backend", '
            '"install": "npm install", "build": "npm run build", '
            '"start": "node dist/index.js", "port": 8000, '
            '"health": "/health"}\n'
            "]}\n"
            "EOF\n"
            "```\n"
            "Include ALL services the project needs (frontend AND "
            "backend if both exist). Each service needs: name, cwd, "
            "install, build, start, port, health.\n\n"
            "**CRITICAL rules for the manifest**:\n"
            "- `start` must work in a **clean shell** (no PATH mods)\n"
            "- Use `npx <cmd>` for local binaries "
            "(e.g. `npx vite preview --port 3000`, `npx tsx`)\n"
            "- Use `node dist/xxx.js` for compiled output\n"
            "- Use `python -m <module>` for Python\n"
            "- NEVER use bare `vite`, `tsc`, `tsx`\n"
            "- If `build` is set, `start` must serve the **build "
            "output** (e.g. `npx vite preview`, `npx serve dist`, "
            "`node dist/server.js`). Do NOT use dev server after build.\n"
            "- If no `build`, use dev server (e.g. `npx vite --port 3000`)\n"
            "- `health` must return HTTP 2xx — use `/` for frontend, "
            "`/health` for backend. NEVER use `/docs`.\n\n"
            "### Step 4: Start and verify\n"
            "- Install dependencies, run build\n"
            "- Start service, curl health endpoint\n"
            "- If it fails, fix code and update manifest if needed\n"
            "- Retry (max 3 attempts)\n\n"
            "### Output\n\n"
            "Your final output MUST contain exactly one of:\n\n"
            "Success (service running and verified):\n"
            "```\nSELF_TEST_COMPLETE: http://localhost:<port>\n```\n\n"
            "Failure:\n"
            "```\nSELF_TEST_FAILED: <brief error>\n```\n\n"
            "**CRITICAL**: Do NOT stop the service. Leave it running. "
            "The next phase (acceptance) will test against it in the "
            "same directory.\n"
        )

    @staticmethod
    def _parse_self_test_url(output_text: str) -> str | None:
        """Extract service URL from self-test output."""
        import re
        m = re.search(r"SELF_TEST_COMPLETE:\s*(https?://\S+)", output_text)
        if m:
            return m.group(1).rstrip(".,;)`'\"")
        return None

    @staticmethod
    def _parse_self_test_failure(output_text: str) -> str:
        """Extract failure reason from self-test output."""
        import re
        m = re.search(r"SELF_TEST_FAILED:\s*(.+?)(?:\n|$)", output_text)
        if m:
            return m.group(1).strip()
        return output_text[-300:] if output_text else "Unknown failure"

    # ------------------------------------------------------------------
    # Phase E: Acceptance
    # ------------------------------------------------------------------

    _ENV_FIX_MAX_RETRIES = 2

    async def _pre_acceptance_check(
        self,
        consensus: dict,
        service_url: str | None = None,
    ) -> list[dict]:
        """Lightweight integration check before full acceptance.

        Curls each service's health endpoint and api_contracts paths.
        Returns list of issues, empty if all checks pass.
        """
        issues: list[dict] = []
        # v110: stash for residual env issues (port_unreachable /
        # port_drifted / health_unreachable) so LLM Acceptance can
        # see them as hints.  We no longer early-exit with env_failed
        # when micro-fix can't resolve; LLM scores and emits
        # targeted action_items instead.
        self._pending_precheck_env_issues = []
        repos = consensus.get("repos", [])
        contracts = consensus.get("api_contracts", [])

        if not repos:
            return issues

        for repo in repos:
            name = repo.get("name", "")
            port = repo.get("port", 0)
            if not port:
                continue
            agents = repo.get("agents", [])
            url = f"http://localhost:{port}/"
            try:
                proc = await asyncio.create_subprocess_exec(
                    "curl", "-s", "-o", "/dev/null",
                    "-w", "%{http_code}",
                    "--max-time", "5", url,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                _out, _ = await asyncio.wait_for(
                    proc.communicate(), timeout=10,
                )
                if proc.returncode != 0:
                    # v103 #3: distinguish drift from unreachable.
                    # Ask CollectURLs to refresh self._healthy_services,
                    # then consult that structured list to see whether
                    # the same service is alive on a different port.
                    # If so, emit port_drifted (actionable: agent must
                    # migrate) instead of a plain unreachable.
                    try:
                        await self._collect_agent_service_urls()
                    except Exception:
                        pass
                    alive_ports = _alive_ports_from_healthy_services(
                        getattr(self, "_healthy_services", []),
                    )
                    actual = alive_ports.get(name)
                    if actual and actual != port:
                        issues.append({
                            "type": "port_drifted",
                            "service": name,
                            "declared_port": port,
                            "actual_port": actual,
                            "agents": agents,
                            "message": (
                                f"服务 {name} 漂移：约定 {port}, "
                                f"实际运行在 {actual}。请 "
                                f"`fuser -k {actual}/tcp` 并改为 "
                                f"监听 {port}。"
                            ),
                        })
                    else:
                        issues.append({
                            "type": "port_unreachable",
                            "service": name,
                            "port": port,
                            "agents": agents,
                            "message": (
                                f"服务 {name} 在端口 {port} 不可达。"
                                f"请检查服务是否启动在正确的端口。"
                                f"共识要求端口: {port}"
                            ),
                        })
                else:
                    logger.info(
                        "[PreCheck] %s :%d OK", name, port,
                    )
                    # D2: verify declared health endpoint returns 2xx.
                    # v93 had backend port reachable but /health 404
                    # because the agent never implemented the endpoint.
                    _health = repo.get("health") or ""
                    if _health and _health != "/":
                        _hurl = f"http://localhost:{port}{_health}"
                        try:
                            _hp = await asyncio.create_subprocess_exec(
                                "curl", "-sf", "--max-time", "3", _hurl,
                                stdout=asyncio.subprocess.PIPE,
                                stderr=asyncio.subprocess.PIPE,
                            )
                            await asyncio.wait_for(
                                _hp.communicate(), timeout=5,
                            )
                            if _hp.returncode != 0:
                                issues.append({
                                    "type": "health_unreachable",
                                    "service": name,
                                    "port": port,
                                    "health": _health,
                                    "agents": agents,
                                    "message": (
                                        f"服务 {name} 的 health 端点 "
                                        f"{_hurl} 返回非 2xx (rc="
                                        f"{_hp.returncode})。请实现此"
                                        f"端点并返回 200。"
                                    ),
                                })
                        except Exception:
                            pass
            except Exception as exc:
                # v103 #3: same drift-vs-unreachable distinction as the
                # rc!=0 branch above.  Connection errors on the declared
                # port may coexist with the service alive on a drifted
                # port — prefer the actionable message.
                try:
                    await self._collect_agent_service_urls()
                except Exception:
                    pass
                alive_ports = _alive_ports_from_healthy_services(
                    getattr(self, "_healthy_services", []),
                )
                actual = alive_ports.get(name)
                if actual and actual != port:
                    issues.append({
                        "type": "port_drifted",
                        "service": name,
                        "declared_port": port,
                        "actual_port": actual,
                        "agents": agents,
                        "message": (
                            f"服务 {name} 漂移：约定 {port}, "
                            f"实际运行在 {actual}。请 "
                            f"`fuser -k {actual}/tcp` 并改为 "
                            f"监听 {port}。"
                        ),
                    })
                else:
                    issues.append({
                        "type": "port_unreachable",
                        "service": name,
                        "port": port,
                        "agents": agents,
                        "message": (
                            f"服务 {name} 在端口 {port} 连接失败: "
                            f"{type(exc).__name__}"
                        ),
                    })

        # Check api_contracts paths
        # v108.1: api_unreachable demoted from blocking issue to
        # non-blocking warning + stash (same pattern as T3 drift).
        # Rationale: v108.0 smoke looped 3x env_failed because a
        # backend code bug returned non-2xx on /api/*, micro-fix
        # could not resolve (real code bug, not env issue), agent
        # fix response=False, PreCheck env_failed → LLM never ran.
        # Route registration / handler correctness is a code-quality
        # concern the LLM Acceptance layer should judge, not an
        # environment blocker. Real env problems (port unreachable,
        # health endpoint 4xx) remain in ``issues`` above.
        self._pending_precheck_api_errors = []
        api_errors = []
        for contract in contracts:
            path = contract.get("path", "")
            method = contract.get("method", "GET").upper()
            provider = contract.get("provider", "")
            # Find provider port
            provider_port = 0
            for repo in repos:
                if repo.get("name") == provider:
                    provider_port = repo.get("port", 0)
                    break
            if not provider_port or not path:
                continue
            url = f"http://localhost:{provider_port}{path}"
            try:
                curl_args = ["curl", "-sf", "--max-time", "5"]
                if method != "GET":
                    curl_args.extend(["-X", method])
                curl_args.append(url)
                proc = await asyncio.create_subprocess_exec(
                    *curl_args,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                _, _ = await asyncio.wait_for(
                    proc.communicate(), timeout=10,
                )
                if proc.returncode != 0:
                    api_errors.append({
                        "type": "api_unreachable",
                        "service": provider,
                        "path": path,
                        "method": method,
                        "port": provider_port,
                        "agents": [
                            a for r in repos
                            if r.get("name") == provider
                            for a in r.get("agents", [])
                        ],
                        "message": (
                            f"API {method} {path} 在 {provider}"
                            f":{provider_port} 返回错误。"
                            "请确认路由已注册且端口正确。"
                        ),
                    })
            except Exception:
                pass
        if api_errors:
            logger.warning(
                "[PreCheck] api contracts: %d path(s) returned "
                "non-2xx - deferred to acceptance feedback "
                "(non-blocking, continue to acceptance)",
                len(api_errors),
            )
            for iss in api_errors:
                logger.warning("  - %s", iss.get("message", iss))
            self._pending_precheck_api_errors = api_errors

        # v104 #7-A: contract drift detection.  Grep frontend code
        # for fetch/axios URLs and flag any not in consensus
        # api_contracts.
        #
        # v108 T3: contract drift is demoted from a blocking PreCheck
        # issue to acceptance feedback.  Rationale: v107.0 smoke looped
        # for 2+ hours because micro-fix could not resolve drift
        # (R1 7->7, R2 6->6), PreCheck then env_failed and every round
        # scored 0 without the LLM ever judging the real delivery.
        # Drift has UX/API-cap fallbacks downstream, so the LLM will
        # score real code + we surface drift as recommendations.
        # We stash drift on the instance so the acceptance phase (and
        # tests) can pick it up, but do NOT append to ``issues`` — the
        # caller's ``_send_precheck_fixes`` / env_failed branch must
        # only fire for genuinely blocking issues (service unreachable,
        # health check 4xx/5xx, api route 404).
        self._pending_precheck_drift = []
        try:
            repos_dir = getattr(
                self.workspace, "repo_dir", None,
            ) or getattr(self, "_shared_dir", "/workspace/delivery")
            drift = _check_contract_drift(
                repos_dir, consensus.get("api_contracts", []),
            )
            if drift:
                logger.warning(
                    "[PreCheck] contract drift: %d undeclared URL(s) "
                    "- deferred to acceptance feedback "
                    "(non-blocking, continue to acceptance)",
                    len(drift),
                )
                for iss in drift:
                    logger.warning("  - %s", iss.get("message", iss))
                # v108 T4: before stashing drift as feedback, try to
                # auto-patch api_spec.json with the undeclared URLs.
                # Each patched URL is removed from the stash so
                # acceptance only surfaces truly-unresolved drift.
                try:
                    llm_cfg = (
                        self.config.get("acceptance_llm_config")
                        or self.config.get("llm_config")
                        or {}
                    )
                    added = await self._micro_fix_contract_drift(
                        drift, llm_config=llm_cfg,
                    )
                except Exception as _fx_exc:
                    logger.warning(
                        "[micro-fix] unexpected failure: %s",
                        _fx_exc,
                    )
                    added = 0
                if added:
                    # Refresh declared set from disk and prune drift.
                    try:
                        shared = getattr(
                            self, "_shared_dir", None,
                        ) or "/workspace/shared"
                        _spec_path = os.path.join(
                            shared, "contracts", "api_spec.json",
                        )
                        with open(_spec_path, encoding="utf-8") as _f:
                            _spec = json.load(_f)
                        if isinstance(_spec, list):
                            _declared = {
                                (e.get("path") or "").split(
                                    "?", 1,
                                )[0]
                                for e in _spec
                                if isinstance(e, dict)
                                and e.get("path")
                            }
                        else:
                            _declared = set()
                    except Exception:
                        _declared = set()
                    drift = [
                        d for d in drift
                        if d.get("url") not in _declared
                    ]
                self._pending_precheck_drift = list(drift)
        except Exception as _e:
            logger.warning("contract drift scan failed: %s", _e)

        # Deterministic port-contract check: frontend proxy target must
        # point at a declared backend port (project 729 root cause).
        # Stashed for the acceptance phase to prepend to feedback +
        # fatal_files; never appended to blocking ``issues`` — it is a
        # code-config fix, not an env blocker.
        self._pending_precheck_port_mismatch = []
        try:
            _delivery = getattr(
                self.workspace, "repo_dir", None,
            ) or getattr(self, "_shared_dir", None)
            _shared = getattr(self, "_shared_dir", None)
            port_issues = _check_port_contract(
                _shared, _delivery, consensus,
            )
            if port_issues:
                logger.warning(
                    "[PreCheck] port-contract: %d proxy mismatch(es)",
                    len(port_issues),
                )
                for iss in port_issues:
                    logger.warning("  - %s", iss.get("message", iss))
                self._pending_precheck_port_mismatch = list(port_issues)
        except Exception as _pe:
            logger.warning("port-contract check failed: %s", _pe)

        if issues:
            logger.warning(
                "[PreCheck] %d issue(s):", len(issues),
            )
            for iss in issues:
                logger.warning("  - %s", iss["message"])
        else:
            logger.info("[PreCheck] All services OK")
        # v110: snapshot residual env issues for LLM Acceptance hints.
        # These are whatever non-demoted issues survived (drift and
        # api_errors are already demoted above into their own
        # stashes).  Even if a caller attempts micro-fix and fails,
        # the LLM sees these via _format_precheck_hints(env_issues=...).
        self._pending_precheck_env_issues = list(issues)
        return issues

    def _merge_port_mismatch_into_acceptance(
        self,
        acceptance: dict,
    ) -> None:
        """Prepend deterministic port-contract mismatches to acceptance.

        Reads ``self._pending_precheck_port_mismatch`` (populated by
        `_pre_acceptance_check`) and, for each mismatch, inserts a fix
        instruction at the front of ``acceptance['recommendations']``
        (which seeds the next round's ``acceptance_feedback``) and adds
        the offending file to ``acceptance['fatal_files']`` so it takes
        part in selective-revert protection.  No-op when there are no
        mismatches, guaranteeing zero side effects for consistent /
        backend-less projects.

        Args:
            acceptance (`dict`):
                The acceptance result dict to mutate in place.
        """
        mismatches = getattr(self, "_pending_precheck_port_mismatch", None)
        if not mismatches or not isinstance(acceptance, dict):
            return
        recs = acceptance.get("recommendations")
        if not isinstance(recs, list):
            recs = []
        fatal = acceptance.get("fatal_files")
        if not isinstance(fatal, list):
            fatal = []
        # Preserve mismatch order at the very front of recommendations.
        prepend: list[str] = []
        for iss in mismatches:
            prepend.append(f"[端口契约] {iss.get('message', '')}")
            _f = iss.get("file")
            if _f and _f not in fatal:
                fatal.insert(0, _f)
        acceptance["recommendations"] = prepend + recs
        acceptance["fatal_files"] = fatal
        logger.info(
            "[PreCheck] injected %d port-contract fix(es) into "
            "acceptance feedback + fatal_files",
            len(mismatches),
        )
        # Consume once — the next round's PreCheck repopulates the stash.
        self._pending_precheck_port_mismatch = []

    # v110 DEPRECATED: _build_precheck_failed_round_result is orphaned.
    # Both call sites (R1 path ~line 5507 and fix-round path ~line 6179)
    # no longer invoke this — v110 lets LLM Acceptance evaluate even
    # when micro-fix fails, because env_failed produced no
    # action_items and caused a death-loop.  Left as dead code (not
    # deleted) in case external callers/monkey-patches reference it;
    # scheduled for removal after v110 bakes in.
    def _build_precheck_failed_round_result(
        self,
        round_result: dict,
        issues: list[dict],
    ) -> dict:
        """Populate round_result for a PreCheck fail-early short-circuit.

        Called when micro-fix cannot resolve the PreCheck issues and we
        refuse to score a broken environment.  Sets status=env_failed,
        score=0, reason=precheck_fail_early, per_requirement={}, and a
        truncated recommendations list.  Emits the topology completion
        event so the frontend doesn't stall on 'running'.

        .. deprecated:: v110
            Orphaned.  See module-level comment above the method.
            Retained as dead code.  If this logs an error, a
            regression has reintroduced the env_failed early-exit.
        """
        logger.error(
            "[v110 DEPRECATED] _build_precheck_failed_round_result "
            "called — this should never happen after v110. "
            "Caller stack will help identify the regression.",
            stack_info=True,
        )
        logger.error(
            "[PreCheck] env_failed early exit: micro-fix could not "
            "resolve %d issue(s). Skipping acceptance to avoid "
            "LLM-scored false positives on a broken environment.",
            len(issues),
        )
        round_result["acceptance"] = {
            "status": "env_failed",
            "score": 0.0,
            "recommendations": [
                f"PreCheck issue: {i.get('message', str(i))[:160]}"
                for i in issues[:10]
            ],
            "reason": "precheck_fail_early",
            "per_requirement": {},
        }
        round_result["success"] = False
        try:
            self.sse.on_topology_update("accept-main", "completed")
        except Exception:
            pass  # SSE best-effort
        return round_result

    async def _send_precheck_fixes(
        self,
        issues: list[dict],
        llm_config: dict,
        consensus: dict | None = None,
        service_url: str | None = None,
    ) -> bool:
        """Send targeted fix instructions to agents for pre-check issues.

        After dispatching fixes, this re-runs ``_pre_acceptance_check``
        (when *consensus* is supplied) so the caller can decide whether
        to continue into acceptance or short-circuit as ``env_failed``.

        Args:
            issues: Issue dicts from a prior ``_pre_acceptance_check``.
            llm_config: LLM configuration passed through to agents.
            consensus: Original consensus used by the initial precheck.
                When omitted, the re-probe is skipped and the method
                returns ``False`` conservatively (issues unresolved).
            service_url: Running service URL forwarded to the re-probe.

        Returns:
            ``True`` iff every issue's re-check passed after the fix
            attempt. ``False`` on any remaining failure, timeout, A2A
            error, or when *consensus* is not provided.
        """
        # Group issues by agent
        agent_issues: dict[str, list[str]] = {}
        for iss in issues:
            for aid in iss.get("agents", []):
                agent_issues.setdefault(aid, []).append(
                    iss["message"]
                )

        for aid, msgs in agent_issues.items():
            inst = self._agent_instances.get(aid)
            if not inst:
                continue
            fix_text = (
                "## 紧急修复：集成检查失败\n\n"
                "以下问题必须立即修复：\n"
                + "\n".join(f"- {m}" for m in msgs)
                + "\n\n请检查以下内容：\n"
                "1. 读取 `/workspace/shared/services.json` "
                "确认端口配置\n"
                "2. 检查你的启动脚本/配置中的端口\n"
                "3. 修改为正确端口后重启服务\n"
                "4. 用 curl 验证修复"
            )
            agent_url = getattr(inst, "a2a_url", "") or getattr(inst, "url", "")
            if not agent_url:
                continue
            logger.info(
                "[PreCheck] Sending fix to %s: %s",
                aid, msgs[0][:100],
            )
            try:
                output = await self.executor.execute_board(
                    agent_url=agent_url,
                    agent_role=getattr(inst, "role", "developer"),
                    agent_id=aid,
                    context=fix_text,
                )
                logger.info(
                    "[PreCheck] Fix response from %s: success=%s",
                    aid, output.get("success") if isinstance(output, dict) else "ok",
                )
            except Exception as exc:
                logger.warning(
                    "[PreCheck] Fix request to %s failed: %s",
                    aid, exc,
                )

        # Re-probe to confirm the fix dispatch actually resolved the
        # issues.  Without this, the caller would blindly continue to
        # LLM-scored acceptance on a still-broken env (v97–v100 bug:
        # frontend Mock surface scored ~32% UX and looked like a
        # "real failed round" instead of "env too broken to score").
        if consensus is None:
            logger.warning(
                "[PreCheck] no consensus provided; treating %d "
                "issue(s) as unresolved", len(issues),
            )
            return False
        try:
            new_issues = await self._pre_acceptance_check(
                consensus, service_url,
            )
        except Exception as exc:
            logger.warning(
                "[PreCheck] re-probe after fix failed: %s", exc,
            )
            return False
        resolved = len(new_issues) == 0
        logger.info(
            "[PreCheck] micro-fix outcome: %d → %d issues "
            "(resolved=%s)",
            len(issues), len(new_issues), resolved,
        )
        return resolved

    async def _micro_fix_contract_drift(
        self,
        drift: list[dict],
        llm_config: dict | None = None,
        spec_path: str | None = None,
    ) -> int:
        """Auto-patch ``api_spec.json`` with undeclared URLs.

        v108 T4: v107.0 smoke rounds showed the old A2A-based
        micro-fix making zero progress on contract drift (R1 7→7,
        R2 6→6) because no code path actually wrote to
        ``api_spec.json``.  This method asks the LLM to propose
        minimal contract entries (path + method + provider +
        description) for the undeclared URLs, validates the
        response, and appends the accepted entries to the on-disk
        contract list.

        The shared consensus contract file is a JSON **list** of
        ``{path, method, provider, consumer, description}`` dicts
        (see the Manager ``submit_consensus`` tool schema around
        line 9629), not an OpenAPI ``paths`` object.  We keep that
        shape so downstream PreCheck re-scans and fix-round lock
        reads continue to work.

        Args:
            drift (`list[dict]`):
                Drift entries from ``_check_contract_drift`` — each
                must carry a ``url`` field.
            llm_config (`dict | None`, optional):
                LLM config dict (anthropic_api_key / anthropic_base_url
                / model).  When missing or incomplete, the method
                silently returns 0 — the orchestrator can still run
                with drift as feedback, just without auto-repair.
            spec_path (`str | None`, optional):
                Override for the contract file path.  When ``None``,
                defaults to
                ``<self._shared_dir>/contracts/api_spec.json``.

        Returns:
            `int`:
                Number of URLs newly appended to the contract list.
                ``0`` means nothing changed — reasons are logged.
        """
        if not drift:
            return 0

        urls = sorted({
            d.get("url", "") or "" for d in drift
            if isinstance(d, dict) and d.get("url")
        })
        if not urls:
            logger.info(
                "[micro-fix] no drift URLs extracted (empty 'url' "
                "fields); skipping",
            )
            return 0

        shared = getattr(self, "_shared_dir", None) or "/workspace/shared"
        path = spec_path or os.path.join(
            shared, "contracts", "api_spec.json",
        )

        # Load existing spec.  We accept the historical list shape
        # (consensus schema) AND a defensive dict-with-"paths" shape
        # (an OpenAPI-style file a human might drop in).  Everything
        # else is treated as empty.
        existing: list[dict] = []
        existing_paths: set[str] = set()
        try:
            with open(path, encoding="utf-8") as f:
                loaded = json.load(f)
        except FileNotFoundError:
            logger.info(
                "[micro-fix] %s does not exist yet; will create it "
                "with drift-derived entries", path,
            )
            loaded = []
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning(
                "[micro-fix] failed to read %s: %s; aborting",
                path, exc,
            )
            return 0

        if isinstance(loaded, list):
            existing = [e for e in loaded if isinstance(e, dict)]
            existing_paths = {
                (e.get("path") or "").split("?", 1)[0]
                for e in existing if e.get("path")
            }
        elif isinstance(loaded, dict) and isinstance(
            loaded.get("paths"), dict,
        ):
            existing_paths = {
                p.split("?", 1)[0] for p in loaded["paths"].keys()
            }
            # Flatten to list form so the write-back below stays
            # uniform.  We preserve method/summary when present.
            for p, entry in loaded["paths"].items():
                if not isinstance(entry, dict):
                    continue
                for method, meta in entry.items():
                    existing.append({
                        "path": p,
                        "method": method.upper(),
                        "description": (
                            (meta or {}).get("summary", "")
                            if isinstance(meta, dict) else ""
                        ),
                    })

        # Filter urls that are already declared (defensive; scanner
        # should have done this, but fix rounds re-use a locked
        # contract file that may have grown).
        urls = [u for u in urls if u not in existing_paths]
        if not urls:
            logger.info(
                "[micro-fix] all %d drift URLs already declared; "
                "nothing to patch", len(drift),
            )
            return 0

        cfg = llm_config or {}
        api_key = cfg.get("anthropic_api_key") or ""
        base_url = cfg.get("anthropic_base_url") or ""
        model = cfg.get("model") or ""
        if not (api_key and base_url and model):
            logger.info(
                "[micro-fix] llm_config incomplete "
                "(api_key=%s base_url=%s model=%s); skipping "
                "auto-patch, drift remains as feedback",
                bool(api_key), bool(base_url), bool(model),
            )
            return 0

        prompt = (
            "下面是前端代码里 fetch/axios 用到的 URL，但还没有在 "
            "api_spec.json 里声明：\n"
            + "\n".join(f"- {u}" for u in urls)
            + "\n\n已声明的 path 列表（用于去重）:\n"
            + "\n".join(f"- {p}" for p in sorted(existing_paths))
            + "\n\n请为每个未声明的 URL 生成一条最小合约条目。"
            "**必须严格返回可 json.loads 的 JSON 数组**，不要 "
            "markdown 代码块，不要解释文本。每个元素格式：\n"
            '{"path": "/api/xxx", "method": "GET", '
            '"provider": "backend", "consumer": "frontend", '
            '"description": "..."}\n'
            "method 请合理猜测（GET/POST/PUT/DELETE）。provider "
            "固定写 'backend'，consumer 固定写 'frontend'。"
            "description 用一句中文说明该接口用途。"
        )

        try:
            import anthropic
            client = anthropic.AsyncAnthropic(
                base_url=base_url, api_key=api_key,
            )
            resp = await asyncio.wait_for(
                client.messages.create(
                    model=model,
                    max_tokens=2048,
                    messages=[{"role": "user", "content": prompt}],
                ),
                timeout=90,
            )
            text = " ".join(
                b.text for b in resp.content if b.type == "text"
            ).strip()
        except Exception as exc:
            logger.warning(
                "[micro-fix] LLM call failed: %s; drift remains "
                "as feedback", exc,
            )
            return 0

        # Strip ```json ... ``` fences defensively even though the
        # prompt says not to emit them.
        if text.startswith("```"):
            # Remove opening fence line + closing fence.
            parts = text.split("\n", 1)
            text = parts[1] if len(parts) > 1 else ""
            if text.rstrip().endswith("```"):
                text = text.rstrip()[:-3].rstrip()
            if text.startswith("json\n"):
                text = text[5:]

        try:
            parsed = json.loads(text)
        except (ValueError, TypeError) as exc:
            logger.warning(
                "[micro-fix] LLM returned non-JSON; first 200 "
                "chars=%r err=%s", text[:200], exc,
            )
            return 0

        # Accept either a plain list, or a dict with a "paths" key
        # in case the model ignored the instruction.
        candidates: list[dict] = []
        if isinstance(parsed, list):
            candidates = [c for c in parsed if isinstance(c, dict)]
        elif isinstance(parsed, dict) and isinstance(
            parsed.get("paths"), dict,
        ):
            for p, entry in parsed["paths"].items():
                if not isinstance(entry, dict):
                    continue
                for method, meta in entry.items():
                    candidates.append({
                        "path": p,
                        "method": method.upper(),
                        "provider": "backend",
                        "consumer": "frontend",
                        "description": (
                            (meta or {}).get("summary", "")
                            if isinstance(meta, dict) else ""
                        ),
                    })
        else:
            logger.warning(
                "[micro-fix] LLM response shape unexpected: %s",
                type(parsed).__name__,
            )
            return 0

        added = 0
        for entry in candidates:
            p = (entry.get("path") or "").split("?", 1)[0]
            if not p or p in existing_paths:
                continue
            # Only patch entries the scanner actually flagged — do
            # not let the LLM expand the surface.
            if p not in set(urls):
                continue
            existing.append({
                "path": p,
                "method": (entry.get("method") or "GET").upper(),
                "provider": entry.get("provider") or "backend",
                "consumer": entry.get("consumer") or "frontend",
                "description": entry.get("description") or "",
            })
            existing_paths.add(p)
            added += 1

        if not added:
            logger.info(
                "[micro-fix] LLM proposed 0 usable entries "
                "(candidates=%d); drift remains as feedback",
                len(candidates),
            )
            return 0

        # Write back atomically.
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(existing, f, ensure_ascii=False, indent=2)
        except OSError as exc:
            logger.warning(
                "[micro-fix] failed to write %s: %s", path, exc,
            )
            return 0

        logger.info(
            "[micro-fix] patched api_spec.json: +%d entries "
            "(drift %d → %d)",
            added, len(drift), max(0, len(drift) - added),
        )
        return added

    async def _run_acceptance(
        self,
        llm_config: dict,
        *,
        service_url: str | None = None,
    ) -> dict[str, Any]:
        """Run two-phase acceptance with environment hot-fix loop.

        If the acceptance prep phase fails (project won't build or
        start), this method sends an A2A fix request to a coding
        agent, waits for the fix, re-clones the delivery repo, and
        retries acceptance. Up to ``_ENV_FIX_MAX_RETRIES`` retries.

        When *service_url* is provided (from Phase D.5 self-test),
        the prep phase is skipped entirely.

        Args:
            llm_config: LLM configuration dict.
            service_url: Running service URL from self-test, if any.

        Returns:
            Dict with keys: status, score, checks, recommendations,
            per_requirement, report_s3_key.
        """
        from ._acceptance import AcceptanceValidator
        from hivecore_core.ones.task_board import TaskItem

        cfg = dict(self.config)
        cfg.setdefault("tenant_id", self.tenant_id)
        cfg.setdefault("project_id", self.project_id)
        cfg.setdefault("execution_round_id", self.execution_round_id)

        # Restore passed requirements from previous round so acceptance
        # validates ALL requirements, not just the ones in the fix graph.
        # Fix rounds only include failed requirements in the task graph,
        # but acceptance must check everything to catch regressions.
        prev_per_req = self.config.get("_prev_acceptance_per_req", {})
        orig_descs = self.config.get("_original_req_descriptions", {})
        for rid, rdata in prev_per_req.items():
            if rid not in self.task_board.global_tasks:
                # Use original requirement description, fall back to
                # acceptance reason.
                desc = orig_descs.get(rid, "")
                if not desc and isinstance(rdata, dict):
                    desc = rdata.get("reason", rid)
                self.task_board.global_tasks[rid] = TaskItem(
                    task_id=rid,
                    description=desc or rid,
                    status="completed",
                )
                logger.info(
                    "Restored requirement %s for full re-validation",
                    rid,
                )

        # Anti-drift: fix rounds overwrite task_board with subtask ids
        # (e.g. `task-001-project-scaffold`, `backend-init-001`), causing
        # acceptance to score subtasks instead of original requirements
        # when prev_per_req is empty (e.g. R1 LLM 429 lost per_req).
        # Inject original requirements from _requirements_data as the
        # source of truth, and pass the canonical id set to the validator
        # so it filters out subtask ids in global_tasks.
        # v112 C2: task_board 注入要对齐 intent.requirements 的 sub-id
        # （_split_req_by_standards 的拆分结果），否则 acceptance lookup 错位
        original_req_ids: list[str] = []
        for req in getattr(self, "_requirements_data", None) or []:
            if req.get("type") != "requirement":
                continue
            parent_rid = f"req-{req['id']}"
            content = req.get("content") or parent_rid
            standards = req.get("delivery_standards", []) or []
            split_reqs = _split_req_by_standards(
                parent_rid, content, standards,
            )
            for sub_id, sub_content, sub_std_text in split_reqs:
                original_req_ids.append(sub_id)
                if sub_id in self.task_board.global_tasks:
                    continue
                desc = sub_content or sub_id
                if sub_std_text:
                    desc = f"{desc}\n\nDelivery standards: {sub_std_text}"
                self.task_board.global_tasks[sub_id] = TaskItem(
                    task_id=sub_id,
                    description=desc,
                    status="completed",
                )
                logger.info(
                    "Injected original req %s for acceptance "
                    "(anti-drift)", sub_id,
                )
        if original_req_ids:
            cfg["_original_req_ids"] = original_req_ids

        raw_manifests = self._collect_raw_manifests()
        logger.info(
            "[Acceptance] service_url=%s all_services=%s raw_manifests=%d",
            service_url,
            [s.get("name") for s in getattr(self, "_healthy_services", [])],
            len(raw_manifests),
        )

        # v104 #1-A: thread consensus so AcceptanceValidator's
        # file-ownership-map fallback (repo-prefix → agent) activates.
        consensus = self.config.get("_original_consensus") or {}

        for attempt in range(1 + self._ENV_FIX_MAX_RETRIES):
            validator = AcceptanceValidator(
                config=cfg,
                workspace=self.workspace,
                sse=self.sse,
                task_board=self.task_board,
                requirement=self.requirement,
                shared_dir=self._shared_dir,
                service_url=service_url,
                all_service_urls=getattr(self, "_healthy_services", []),
                raw_manifests=raw_manifests,
                agent_instances=self._agent_instances,
                executor=self.executor,
                consensus=consensus,
                current_inner_round=self._current_round,
            )
            result = await validator.run(llm_config)

            if result.get("status") != "env_failed":
                return result

            # Self-test already ran — don't retry env fix loop
            if service_url:
                result["status"] = "failed"
                result["score"] = 0.1
                return result

            if attempt >= self._ENV_FIX_MAX_RETRIES:
                logger.warning(
                    "Env fix retries exhausted (%d), returning env_failed",
                    self._ENV_FIX_MAX_RETRIES,
                )
                # Convert to a low score so the round can still
                # proceed to fix-graph based retry.
                result["status"] = "failed"
                result["score"] = 0.1
                return result

            # ── A2A hot-fix: ask an agent to fix the env issue ────
            prep_error = result.get("prep_error", "Unknown env error")
            logger.info(
                "Acceptance env failed (attempt %d/%d), "
                "requesting agent fix: %s",
                attempt + 1, self._ENV_FIX_MAX_RETRIES,
                prep_error[:200],
            )
            self.sse.on_progress(
                phase="acceptance",
                message=f"环境问题，正在请求 Agent 修复 "
                        f"(尝试 {attempt + 1}/{self._ENV_FIX_MAX_RETRIES})...",
            )

            fixed = await self._request_env_fix(prep_error)
            if not fixed:
                logger.warning("Agent env fix failed, skipping retry")
                result["status"] = "failed"
                result["score"] = 0.1
                return result

            # Re-clone delivery repo with the agent's fix
            if self._use_delivery_repo:
                delivery_dir = self.workspace.clone_for_acceptance(
                    "/workspace/delivery"
                )
                self.workspace.repo_dir = delivery_dir

        return result  # Should not reach here

    async def _request_env_fix(self, error_desc: str) -> bool:
        """Ask a coding agent to fix an environment/build issue via A2A.

        Picks the first available agent, pushes a fix task, and waits
        for the agent to complete and deliver.

        Args:
            error_desc: Description of the environment failure.

        Returns:
            True if the agent successfully delivered a fix.
        """
        # Pick first available coding agent (not mcp-agent)
        target_inst = None
        for aid, inst in self._agent_instances.items():
            if "mcp" not in aid.lower():
                target_inst = inst
                break
        if not target_inst:
            logger.warning("No agent available for env fix")
            return False

        fix_task_id = "env-fix-hotfix"
        fix_desc = (
            f"执行 /env-fix 修复以下环境问题：\n\n"
            f"{error_desc}"
        )

        logger.info(
            "Pushing env-fix task to agent %s at %s",
            target_inst.agent_id, target_inst.url,
        )

        # Push task
        board_state = await self.executor.push_tasks_to_agent(
            target_inst.url,
            [{"task_id": fix_task_id, "description": fix_desc}],
        )
        if board_state is None:
            logger.warning("Failed to push env-fix task")
            return False

        # Wait for agent to complete the fix (poll board status)
        import time as _time
        deadline = _time.monotonic() + 300  # 5 min max
        while _time.monotonic() < deadline:
            await asyncio.sleep(10)
            try:
                client = await self._get_http_client(target_inst.url)
                resp = await client.get(
                    f"{target_inst.url}/taskboard/status"
                )
                resp.raise_for_status()
                status = resp.json()
                pending = status.get("pending", 0)
                in_progress = status.get("in_progress", 0)
                if pending == 0 and in_progress == 0:
                    logger.info("Agent env-fix completed")
                    return True
            except Exception:
                logger.debug("Polling agent status failed", exc_info=True)

        logger.warning("Agent env-fix timed out (5 min)")
        return False

    # ------------------------------------------------------------------
    # Phase F: Build + S3 upload
    # ------------------------------------------------------------------

    def _build_frontend_if_needed(self, repo_dir: str) -> str | None:
        """Find frontend build output from agent workspaces.

        Agents already ran ``npm run build`` (or equivalent) during
        their /verify phase.  This method scans agent workspaces for
        existing build output directories rather than rebuilding in
        delivery (which lacks node_modules / devDependencies).

        Scans startup manifests to find the correct workspace and
        build directory, falling back to common directory name
        patterns if manifests don't specify.

        Args:
            repo_dir: Root directory of the delivery project.

        Returns:
            Path to the build output directory, or None if not found.
        """
        import glob as _glob

        # ── Step 1: Read startup manifests to find build info ──
        # Manifests contain cwd and build commands — use them to
        # locate the correct workspace and infer build output.
        manifest_pattern = os.path.join(
            self._shared_dir, "startup_*.json",
        )
        for manifest_path in sorted(_glob.glob(manifest_pattern)):
            try:
                with open(manifest_path) as f:
                    data = json.load(f)
                for svc in data.get("services", []):
                    svc_type = (svc.get("type") or "").lower()
                    svc_name = (svc.get("name") or "").lower()
                    build_cmd = svc.get("build") or ""
                    cwd = svc.get("cwd") or ""
                    # Only care about frontend-like services
                    if not (
                        svc_type == "frontend"
                        or "frontend" in svc_name
                        or "vite" in build_cmd.lower()
                        or "next" in build_cmd.lower()
                        or "react" in build_cmd.lower()
                        or "vue" in build_cmd.lower()
                    ):
                        continue
                    # Resolve cwd to absolute path
                    if cwd and not os.path.isabs(cwd):
                        # cwd is relative to the agent workspace
                        # Try to find the agent workspace from manifest name
                        # e.g. startup_Agent-365-1-xxx.json → agent-Agent-365-1-xxx
                        base = os.path.basename(manifest_path)
                        agent_id = base.replace("startup_", "").replace(".json", "")
                        workspace = f"/workspace/agent-{agent_id}"
                        if not os.path.isdir(workspace):
                            workspace = f"/workspace/{agent_id}"
                        abs_cwd = os.path.join(workspace, cwd)
                    elif cwd:
                        abs_cwd = cwd
                    else:
                        continue
                    # Check for build output in that directory
                    for out_dir in [
                        "dist", "build", "out", ".next", ".output",
                        "public", "_site", "storybook-static",
                    ]:
                        candidate = os.path.join(abs_cwd, out_dir)
                        if os.path.isdir(candidate):
                            logger.info(
                                "Found agent build output at %s "
                                "(from manifest %s)",
                                candidate,
                                os.path.basename(manifest_path),
                            )
                            return candidate
            except (json.JSONDecodeError, OSError):
                continue

        # ── Step 2: Fallback — scan all agent workspaces ──────
        # If manifests didn't help, glob for common output dirs.
        for out_dir in ["dist", "build", "out"]:
            matches = sorted(_glob.glob(
                f"/workspace/agent-*/**/{out_dir}",
                recursive=True,
            ))
            # Filter to directories that look like build output
            # (contain index.html or assets/)
            for m in reversed(matches):
                if not os.path.isdir(m):
                    continue
                has_index = os.path.isfile(os.path.join(m, "index.html"))
                has_assets = os.path.isdir(os.path.join(m, "assets"))
                if has_index or has_assets:
                    logger.info(
                        "Found agent build output at %s (glob fallback)",
                        m,
                    )
                    return m

        logger.info("No pre-built frontend output found in agent workspaces")
        return None

    async def _upload_to_s3(
        self,
        files: list[dict],
        base_dir: str = "",
        path_prefix: str = "",
    ) -> tuple[dict[str, str], list[dict]]:
        """Upload merged files to cloud storage (S3 or OSS).

        Args:
            files: List of file dicts with 'path' keys.
            base_dir: Override base directory for resolving file paths.
                Defaults to ``self.workspace.repo_dir``.
            path_prefix: Extra prefix added to each file's storage key
                (e.g. ``"frontend/"`` for built output).

        Returns:
            Tuple of (s3_keys mapping, file_details list).
            s3_keys: ``{relative_path: storage_key}``
            file_details: ``[{path, s3_key, size_bytes, content_hash}, ...]``
        """
        import hashlib
        import mimetypes

        resolve_dir = base_dir or self.workspace.repo_dir

        prefix = (
            f"deliveries/{self.tenant_id}/{self.project_id}/"
            f"{self.execution_round_id}"
        )

        s3_keys: dict[str, str] = {}
        file_details: list[dict] = []

        for file_info in files:
            rel_path = file_info["path"]
            full_path = os.path.join(resolve_dir, rel_path)

            try:
                with open(full_path, "rb") as f:
                    content = f.read()

                content_hash = hashlib.sha256(content).hexdigest()
                stored_path = f"{path_prefix}{rel_path}" if path_prefix else rel_path
                s3_key = f"{prefix}/{stored_path}"
                content_type, _ = mimetypes.guess_type(rel_path)

                if _upload_bytes(s3_key, content, content_type or ""):
                    s3_keys[stored_path] = s3_key
                    file_details.append({
                        "path": stored_path,
                        "s3_key": s3_key,
                        "size_bytes": len(content),
                        "content_hash": content_hash,
                    })

            except Exception as exc:
                logger.warning("Failed to upload %s: %s", rel_path, exc)

        logger.info("Uploaded %d files to storage", len(s3_keys))
        return s3_keys, file_details

    def _upload_final_result(self, result: dict[str, Any]) -> None:
        """Upload the full orchestration result to cloud storage."""
        key = (
            f"deliveries/{self.tenant_id}/{self.project_id}/"
            f"{self.execution_round_id}/final_result.json"
        )

        # Strip large fields to keep result.json reasonable
        serializable = {
            k: v for k, v in result.items()
            if k != "outputs"
        }
        serializable["outputs_summary"] = [
            {
                "node_id": o.get("node_id"),
                "agent_role": o.get("agent_role"),
                "success": o.get("success"),
                "error": o.get("error", "")[:200],
            }
            for o in result.get("outputs", [])
        ]

        data = json.dumps(serializable, indent=2, default=str).encode("utf-8")
        if _upload_bytes(key, data, "application/json"):
            logger.info("Final result uploaded: %s", key)
        else:
            logger.warning("Failed to upload final result")

        # Upload observability JSONL alongside final_result.json
        jsonl_path = self.sse._jsonl_path
        try:
            with open(jsonl_path, "rb") as f:
                jsonl_data = f.read()
            if jsonl_data:
                jsonl_key = (
                    f"deliveries/{self.tenant_id}/{self.project_id}/"
                    f"{self.execution_round_id}/observability.jsonl"
                )
                if _upload_bytes(jsonl_key, jsonl_data, "application/x-ndjson"):
                    logger.info(
                        "Observability JSONL uploaded: %s (%d bytes)",
                        jsonl_key, len(jsonl_data),
                    )
                else:
                    logger.warning("Failed to upload observability JSONL")
        except FileNotFoundError:
            logger.debug("No observability JSONL file to upload")
        except Exception as exc:
            logger.warning("Failed to upload observability JSONL: %s", exc)

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    async def _cleanup(self, *, keep_services: bool = False) -> None:
        """Stop all agents and clean up worktrees.

        Args:
            keep_services: If True, skip stopping agent processes so that
                running services (node/django) survive for preview keepalive.
                Workspace git cleanup still runs.
        """
        if keep_services:
            logger.info("Cleanup: keeping agent processes alive for preview")
        else:
            instances = list(self._agent_instances.values())
            if instances and not self._sidecar_mode:
                await self.launcher.stop_all(instances)
        self.workspace.cleanup()
        await self.executor.close()


# -----------------------------------------------------------------------
# Plan review helpers
# -----------------------------------------------------------------------


def _fast_reject_check(
    agent_plans: dict[str, dict],
    consensus: dict,
    config_map: dict[str, dict],
) -> list[str]:
    """Check agent plans for fatal boundary violations.

    Returns list of issue descriptions. Empty = pass.
    """
    issues: list[str] = []
    repos = consensus.get("repos", [])

    # Structural check: each deployable template category must have
    # its own repo.  Generalised — not hardcoded to frontend+backend.
    _templates = {
        (config_map.get(aid) or {}).get("template", "")
        for aid in agent_plans.keys()
    }
    _deployable_cats = sorted(_templates & _DEPLOYABLE_TEMPLATES)
    if len(_deployable_cats) >= 2 and len(repos) < len(_deployable_cats):
        issues.append(
            f"团队包含 {len(_deployable_cats)} 种独立部署类别"
            f"（{', '.join(_deployable_cats)}），"
            f"但 consensus 只规划了 {len(repos)} 个仓库。"
            f"必须拆成 ≥{len(_deployable_cats)} 个仓库，每类一个，"
            "各自独立 framework/port/agents，"
            "并在 api_contracts 中定义调用约定。"
        )

    # Build agent_id -> repo_names
    agent_repos: dict[str, set[str]] = {}
    for repo in repos:
        for aid in repo.get("agents", []):
            agent_repos.setdefault(aid, set()).add(repo.get("name", ""))

    all_repo_names = {r.get("name", "") for r in repos if r.get("name")}

    def _file_belongs_to(filepath: str, repo_names: set[str]) -> bool:
        """Check if filepath belongs to any of the given repos."""
        parts = filepath.strip("/").split("/")
        for part in parts:
            if part in repo_names:
                return True
        return False

    for aid, plan in agent_plans.items():
        my_repos = agent_repos.get(aid, set())
        if not my_repos:
            continue
        other_repos = all_repo_names - my_repos
        for st in plan.get("subtasks", []):
            if not isinstance(st, dict):
                continue
            for f in st.get("files", []):
                if _file_belongs_to(f, other_repos) and not _file_belongs_to(f, my_repos):
                    role = config_map.get(aid, {}).get("role", aid)
                    issues.append(
                        f"{role} ({aid}) 越界修改 {f} "
                        f"(该 agent 只负责 "
                        f"{', '.join(my_repos)})"
                    )

    return issues


def _contracts_validate(
    agent_plans: dict[str, dict],
    consensus: dict,
) -> None:
    """Annotate subtasks with contract warnings. Mutates in-place.

    - Adds _contract_warnings to subtasks touching contract-related files
    - Removes files outside agent's repos from subtask file lists
    """
    repos = consensus.get("repos", [])
    contracts = consensus.get("api_contracts", [])
    if not contracts:
        return

    agent_repos: dict[str, set[str]] = {}
    for repo in repos:
        for aid in repo.get("agents", []):
            agent_repos.setdefault(aid, set()).add(repo.get("name", ""))

    _route_patterns = ("routes/", "controllers/", "router/", "api/")
    _client_patterns = ("api/client", "api/admin", "services/api", "utils/api", "lib/api")

    all_repo_names = {r.get("name", "") for r in repos if r.get("name")}

    def _belongs(filepath: str, repo_names: set[str]) -> bool:
        parts = filepath.strip("/").split("/")
        return any(p in repo_names for p in parts)

    for aid, plan in agent_plans.items():
        my_repos = agent_repos.get(aid, set())
        other_repos = all_repo_names - my_repos
        for st in plan.get("subtasks", []):
            if not isinstance(st, dict):
                continue
            warnings: list[str] = []
            clean_files: list[str] = []

            for f in st.get("files", []):
                if my_repos and _belongs(f, other_repos) and not _belongs(f, my_repos):
                    continue
                clean_files.append(f)

                f_lower = f.lower()
                is_route = any(p in f_lower for p in _route_patterns)
                is_client = any(p in f_lower for p in _client_patterns)

                if is_route or is_client:
                    for c in contracts:
                        # v127: defensive — contracts list may contain
                        # non-dict entries (string-form path) when the
                        # consensus LLM returns a flat list of paths
                        # instead of {path, method, provider, consumer}
                        # objects. Round 335 v126 R2 crashed here:
                        # AttributeError: 'str' object has no attribute
                        # 'get'.
                        if not isinstance(c, dict):
                            continue
                        path = c.get("path", "")
                        method = c.get("method", "")
                        provider = c.get("provider", "")
                        consumer = c.get("consumer", "")
                        if is_route:
                            warnings.append(
                                f"{f} 提供接口 {method} {path} "
                                f"(被 {consumer} 消费)，"
                                "修改时保持路径和响应结构不变"
                            )
                        elif is_client:
                            warnings.append(
                                f"{f} 消费接口 {method} {path} "
                                f"(由 {provider} 提供)，"
                                "修改时保持请求路径和参数格式不变"
                            )

            st["files"] = clean_files
            if warnings:
                st["_contract_warnings"] = warnings


# -----------------------------------------------------------------------
# Entry point
# -----------------------------------------------------------------------

def _unwrap_tool_input(data: Any) -> Any:
    """Unwrap DashScope raw_arguments from tool_use input.

    DashScope (Qwen) models sometimes wrap tool arguments in
    ``{"raw_arguments": "<xml>...JSON...</xml>"}`` instead of
    returning the parsed JSON directly.  This function detects
    and unwraps that format.
    """
    if not isinstance(data, dict) or "raw_arguments" not in data:
        return data

    raw = data["raw_arguments"]
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return data

    import re as _re
    raw = _re.sub(r"</?(?:tool_call|function[^>]*)>", "", raw).strip()
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        m = _re.search(r"\{[\s\S]*\}", raw)
        if m:
            try:
                return json.loads(m.group())
            except (json.JSONDecodeError, ValueError):
                pass

    # Use json_repair library — handles truncated strings,
    # unescaped quotes, trailing commas, missing brackets, etc.
    try:
        from json_repair import repair_json
        repaired = repair_json(raw, return_objects=True)
        if isinstance(repaired, dict):
            logger.info(
                "_unwrap_tool_input: json_repair recovered dict "
                "with %d keys", len(repaired),
            )
            return repaired
    except Exception:
        pass

    # Last resort: try to extract score, status, per_requirement
    # using targeted regex even from malformed JSON.
    # This handles cases where the JSON is almost valid but has
    # minor formatting issues that json.loads can't handle.
    import re as _re2
    result: dict[str, Any] = {}
    score_m = _re2.search(r'"score"\s*:\s*(\d+(?:\.\d+)?)', raw)
    status_m = _re2.search(r'"status"\s*:\s*"(\w+)"', raw)
    if score_m:
        result["score"] = float(score_m.group(1))
    if status_m:
        result["status"] = status_m.group(1)

    # Extract per_requirement entries
    # v112 C1: allow optional .{suffix} for sub-ids (req-X.a / req-X.1)
    per_req: dict[str, dict] = {}
    req_pattern = _re2.compile(
        r'"(req-\d+(?:\.[a-z0-9]+)?)"\s*:\s*\{[^}]*?"score"'
        r'\s*:\s*(\d+(?:\.\d+)?)'
        r'[^}]*?"passed"\s*:\s*(true|false)'
        r'[^}]*?"reason"\s*:\s*"([^"]*)"',
        _re2.DOTALL,
    )
    for m in req_pattern.finditer(raw):
        rid = m.group(1)
        per_req[rid] = {
            "score": float(m.group(2)),
            "passed": m.group(3) == "true",
            "reason": m.group(4),
        }
    if per_req:
        result["per_requirement"] = per_req

    if result.get("score") is not None:
        logger.warning(
            "_unwrap_tool_input: regex extraction recovered "
            "score=%s, per_req=%d from malformed raw_arguments",
            result.get("score"), len(per_req),
        )
        return result

    logger.warning(
        "_unwrap_tool_input: failed to parse raw_arguments (len=%d):\n%s",
        len(raw), raw[:2000],
    )
    return data


def _load_config() -> dict[str, Any]:
    """Load orchestration config from environment or file.

    Tries in order:
    1. ORCHESTRATOR_CONFIG_B64 env var (base64-encoded JSON)
    2. CONFIG_FILE env var (path to JSON file)
    3. CONFIG_S3_KEY env var (S3 object key)
    """
    # Option 1: Base64 env var
    b64 = os.environ.get("ORCHESTRATOR_CONFIG_B64", "")
    if b64:
        raw = base64.b64decode(b64).decode("utf-8")
        return json.loads(raw)

    # Option 2: Local file
    config_file = os.environ.get("CONFIG_FILE", "")
    if config_file and os.path.exists(config_file):
        with open(config_file, encoding="utf-8") as f:
            return json.load(f)

    # Option 3: S3
    s3_key = os.environ.get("CONFIG_S3_KEY", "")
    if s3_key:
        import boto3
        bucket = os.environ.get("S3_BUCKET", "hivecore-media-1766251565")
        s3 = boto3.client("s3")
        obj = s3.get_object(Bucket=bucket, Key=s3_key)
        return json.loads(obj["Body"].read().decode("utf-8"))

    raise RuntimeError(
        "No config found. Set ORCHESTRATOR_CONFIG_B64, CONFIG_FILE, "
        "or CONFIG_S3_KEY."
    )


def _install_mcp_hooks() -> None:
    """Install PostToolUse hook so MCP tool results appear in logs.

    Writes a small shell script + merges hook config into the global
    Claude Code settings.json.  This runs from Python (hot-updated)
    rather than start.sh (not re-executed after hot-code update).
    """
    hook_dir = os.path.expanduser("~/.claude/hooks")
    settings_path = os.path.expanduser("~/.claude/settings.json")
    os.makedirs(hook_dir, exist_ok=True)

    # Hook script: log MCP tool results to stderr → container logs
    hook_script = os.path.join(hook_dir, "log-mcp-result.sh")
    with open(hook_script, "w") as f:
        f.write(
            '#!/bin/bash\n'
            'INPUT=$(cat)\n'
            'TOOL=$(echo "$INPUT" | python3 -c "'
            "import sys,json; print(json.load(sys.stdin).get('tool_name',''))"
            '" 2>/dev/null)\n'
            'case "$TOOL" in mcp__*)\n'
            '  RESULT=$(echo "$INPUT" | python3 -c "'
            "import sys,json; d=json.load(sys.stdin); "
            "r=d.get('tool_response',''); "
            "print(str(r)[:500] if not isinstance(r,dict) "
            "else json.dumps(r,ensure_ascii=False)[:500])"
            '" 2>/dev/null)\n'
            '  echo "[MCP-Hook] $TOOL → $RESULT" >&2\n'
            '  echo "[MCP-Hook] $TOOL → $RESULT" >> /tmp/mcp-hook.log\n'
            '  ;;\n'
            'esac\n'
            'exit 0\n'
        )
    os.chmod(hook_script, 0o755)

    # Merge hook into existing settings.json
    settings: dict = {}
    if os.path.isfile(settings_path):
        try:
            with open(settings_path) as f:
                settings = json.load(f)
        except Exception:
            pass

    settings.setdefault("hooks", {})
    settings["hooks"]["PostToolUse"] = [
        {
            "matcher": "mcp__.*",
            "hooks": [
                {
                    "type": "command",
                    "command": hook_script,
                    "timeout": 5,
                }
            ],
        }
    ]

    # v106 T1a — PreToolUse guard for long-running service starts.
    # Hook script comes from the deploy bundle (agent-config/hooks);
    # only register it in settings.json when present so hot-updated
    # code doesn't crash if the guard is missing.
    svc_guard = os.path.join(hook_dir, "pretool-service-guard.sh")
    if os.path.isfile(svc_guard):
        # v106.1 — matcher ".*" so the hook sees every tool call.  The
        # script itself checks tool_name == "Bash" and exits 0 for any
        # other tool, so the wide matcher is safe and sidesteps
        # Claude-Code tool-name casing variations.
        settings["hooks"]["PreToolUse"] = [
            {
                "matcher": ".*",
                "hooks": [
                    {
                        "type": "command",
                        "command": svc_guard,
                        "timeout": 5,
                    }
                ],
            }
        ]
        logger.info(
            "v106 PreToolUse service-guard registered at %s", svc_guard,
        )

    with open(settings_path, "w") as f:
        json.dump(settings, f, ensure_ascii=False, indent=2)

    logger.info("MCP PostToolUse hook installed at %s", hook_script)


def _notify_orchestration_complete(
    orchestrator: "ContainerOrchestrator",
    result: dict[str, Any],
    preview_ready: bool = False,
) -> bool:
    """Notify backend that orchestration is complete via webhook callback.

    This replaces the polling-based approach where the Celery worker
    blocked waiting for the container to finish.  The backend webhook
    handler performs all post-processing (DB update, SSE events,
    container cleanup).

    Args:
        orchestrator: The orchestrator instance.
        result: The final orchestration result dict.
        preview_ready: Whether the container is serving a preview.

    Returns:
        True if the notification succeeded.
    """
    import urllib.request
    import urllib.error

    backend_url = orchestrator.config.get(
        "backend_api_url",
        os.environ.get("BACKEND_API_URL", ""),
    )
    if not backend_url:
        logger.warning("[Callback] No BACKEND_API_URL, cannot notify")
        return False

    payload = json.dumps({
        "execution_round_id": orchestrator.execution_round_id,
        "tenant_id": orchestrator.config.get("tenant_id", ""),
        "project_id": orchestrator.config.get("project_id", ""),
        "success": result.get("success", False),
        "exit_code": 0 if result.get("success") else 1,
        "preview_ready": preview_ready,
    }).encode("utf-8")

    url = f"{backend_url.rstrip('/')}/api/v1/execution/orchestrator-callback/"
    auth_token = orchestrator.config.get(
        "backend_auth_token",
        os.environ.get("BACKEND_AUTH_TOKEN", ""),
    )
    headers = {"Content-Type": "application/json"}
    if auth_token:
        headers["Authorization"] = f"Bearer {auth_token}"

    # Retry up to 3 times with exponential backoff
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=payload, headers=headers)
            with urllib.request.urlopen(req, timeout=15) as resp:
                logger.info(
                    "[Callback] Notified backend: %s (status %d, attempt %d)",
                    url, resp.status, attempt + 1,
                )
                return resp.status < 400
        except Exception as exc:
            logger.warning(
                "[Callback] Attempt %d failed: %s", attempt + 1, exc,
            )
            if attempt < 2:
                import time as _time
                _time.sleep(2 ** attempt)

    logger.error("[Callback] All 3 attempts failed for %s", url)
    return False


async def _agent_hint_relay(orchestrator: "ContainerOrchestrator") -> None:
    """Listen for external hints on Redis and relay to agents via A2A.

    Per-agent workers keep streaming sessions isolated: hints to the
    same agent serialize, hints to different agents run in parallel.
    Main loop only dispatches, never blocks on A2A streaming.

    Message format::

        {"agent_id": "Agent-335-1-xxx", "hint": "use ss instead of fuser"}
    """
    logger.info("[HintRelay] Starting hint relay task")
    redis_url = os.environ.get("REDIS_URL", "")
    round_id = orchestrator.execution_round_id
    if not redis_url or not round_id:
        logger.warning(
            "[HintRelay] Disabled: redis_url=%r round_id=%r",
            redis_url, round_id,
        )
        return

    queue_key = f"agent_hints:{round_id}"
    logger.info("[HintRelay] Listening on %s", queue_key)

    # Per-agent queues + worker tasks
    agent_queues: dict[str, asyncio.Queue] = {}
    agent_workers: dict[str, asyncio.Task] = {}

    async def _agent_worker(agent_id: str) -> None:
        """Process hints for one agent sequentially."""
        q = agent_queues[agent_id]
        while True:
            hint = await q.get()
            if hint is None:  # shutdown signal
                break
            try:
                inst = orchestrator._agent_instances.get(agent_id)
                if not inst:
                    logger.warning(
                        "[HintRelay] Agent %s not found (skip hint)",
                        agent_id,
                    )
                    continue
                agent_url = (
                    getattr(inst, "a2a_url", "")
                    or getattr(inst, "url", "")
                )
                if not agent_url:
                    continue
                logger.info(
                    "[HintRelay] → %s: %s", agent_id, hint[:100],
                )
                # Insert the hint as a normal pending task right after the
                # agent's current task — sidecar's sequential board loop
                # picks it up next, no second a2a stream is opened.
                # Previously used ``execute_board(context=hint)`` which
                # spawned a parallel ``_execute_board`` coroutine in
                # sidecar (same bug postmortem'd for Supervisor).
                try:
                    board = await orchestrator.executor.get_agent_taskboard(
                        agent_url=agent_url,
                    )
                except Exception:
                    board = None
                after_id = None
                if isinstance(board, dict):
                    after_id = board.get("current_task_id") or None
                import uuid as _uuid
                hint_task = {
                    "task_id": (
                        f"external-hint-{_uuid.uuid4().hex[:8]}"
                    ),
                    "description": (
                        "📨 External Hint — 请优先处理：\n\n"
                        f"{hint}\n\n"
                        "处理完成后继续你原本的 task 队列。"
                    ),
                    "status": "pending",
                }
                await orchestrator.executor.insert_tasks_to_agent(
                    agent_url=agent_url, tasks=[hint_task],
                    after_task_id=after_id,
                )
                logger.info(
                    "[HintRelay] ✓ %s hint inserted (after=%s)",
                    agent_id, after_id or "<end>",
                )
            except Exception as exc:
                logger.warning(
                    "[HintRelay] %s hint failed: %s", agent_id, exc,
                )

    client = None
    try:
        import redis as _redis
        client = _redis.from_url(redis_url)
        while True:
            result = await asyncio.to_thread(
                client.brpop, queue_key, timeout=5,
            )
            if not result:
                continue
            try:
                msg = json.loads(result[1])
                agent_id = msg.get("agent_id", "")
                hint = msg.get("hint", "")
                if not agent_id or not hint:
                    logger.warning(
                        "[HintRelay] Invalid message: %s", msg,
                    )
                    continue
                # Lazy-create per-agent queue + worker
                if agent_id not in agent_queues:
                    agent_queues[agent_id] = asyncio.Queue()
                    agent_workers[agent_id] = asyncio.create_task(
                        _agent_worker(agent_id),
                    )
                    logger.info(
                        "[HintRelay] Spawned worker for %s", agent_id,
                    )
                await agent_queues[agent_id].put(hint)
            except Exception as exc:
                logger.warning("[HintRelay] Dispatch failed: %s", exc)
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.exception("[HintRelay] Fatal error")
    finally:
        # Signal workers to exit
        for q in agent_queues.values():
            try:
                q.put_nowait(None)
            except Exception:
                pass
        try:
            if client is not None:
                client.close()
        except Exception:
            pass


async def _supervisor_loop(orchestrator: "ContainerOrchestrator") -> None:
    """Periodic drift detection + auto-hint.

    Scans agent state every 30s, detects deviations from consensus,
    and pushes corrective hints via direct A2A (bypasses Redis).

    Rules implemented (MVP):
    - port_drift: actual listening port != consensus-agreed port
    - boundary_violation: agent modified files outside its repo scope

    Toggle via env: SUPERVISOR_ENABLED=0 to disable.
    """
    if os.environ.get("SUPERVISOR_ENABLED", "1") == "0":
        logger.info("[Supervisor] Disabled via env")
        return

    logger.info("[Supervisor] Starting drift detection loop")
    poll_interval = int(os.environ.get("SUPERVISOR_POLL_SEC", "30"))
    cooldown_sec = int(os.environ.get("SUPERVISOR_COOLDOWN_SEC", "120"))

    sent_hints: dict[tuple[str, str], float] = {}
    # Track repeat count per (agent, drift_key). On repeat we strengthen
    # the wording (mild → strong). The hard-block "ESC" tier still lives
    # in ``_escalate_post_verify`` for port_* drifts that survive multiple
    # taskboard insertions.
    drift_counts: dict[tuple[str, str], int] = {}
    escalation_threshold = int(
        os.environ.get("SUPERVISOR_ESCALATION_COUNT", "3"),
    )
    escalated: set[tuple[str, str]] = set()

    async def _escalate_post_verify(
        agent_id: str, drift_key: str,
    ) -> None:
        """v110.1 — 60s after an escalation task is inserted, check
        whether the agent actually fixed the port. If not, reset
        counters so the detection loop can re-escalate on next drift
        hit."""
        # v115-1b: derive initial expected_port from drift_key as fallback
        try:
            _fallback_port = int(drift_key.split("_", 1)[1])
        except (ValueError, IndexError):
            _fallback_port = None
        # v119.6: post-verify sleep raised 60 → 300. Node/Spring Boot cold
        # starts + npm install + build often exceed 60s; short sleep caused
        # round 154 style "every 60s ESC storm" (14 repeats in 14min).
        _post_verify_sleep = int(
            os.environ.get("SUPERVISOR_POST_VERIFY_SEC", "300"),
        )
        await asyncio.sleep(_post_verify_sleep)
        # v119.6: startup grace 300 → 600 (env-configurable). Spring Boot /
        # Maven / Vite cold-start routinely exceed 5min; 10min fits >95%
        # of framework boot envelopes without masking genuinely dead ports.
        _GRACE_SEC = int(os.environ.get("SUPERVISOR_GRACE_SEC", "600"))
        _start_ts = getattr(orchestrator, "_eci_start_ts", None)
        if _start_ts is not None and (time.time() - _start_ts) < _GRACE_SEC:
            logger.debug(
                "[Supervisor] in startup grace (%.0fs < %ds), skip probe %s %s",
                time.time() - _start_ts, _GRACE_SEC, agent_id, drift_key,
            )
            return
        # v115-1b: re-read services.json each probe so that agent-driven
        # port changes (e.g. agent rewrote services.json with a new port)
        # are recognised instead of using the stale startup-cached value.
        expected_port = _fallback_port
        try:
            import json as _json
            sj_path = "/workspace/shared/services.json"
            with open(sj_path, encoding="utf-8") as _sf:
                _services = _json.load(_sf)
            if isinstance(_services, dict):
                for _svc in _services.values():
                    if (
                        isinstance(_svc, dict)
                        and agent_id in (_svc.get("agents") or [])
                    ):
                        expected_port = _svc.get("port", expected_port)
                        break
        except Exception as _re:
            logger.debug("[v115-1b] services.json re-read failed: %s", _re)
        if expected_port is None:
            return
        actual_ports = _listening_ports()
        if expected_port not in actual_ports:
            # v119.6: exponential backoff on repeated ESC to avoid log
            # storm (round 154 saw 14 identical ESC lines in 14min).
            _esc_count_key = (agent_id, drift_key, "esc_count")
            _n = drift_counts.get(_esc_count_key, 0) + 1
            drift_counts[_esc_count_key] = _n
            # Backoff schedule: 1→0s, 2→120s, 3→300s, 4+→600s extra delay
            # before clearing escalated (so next detection can re-fire).
            _extra = [0, 120, 300, 600][min(_n - 1, 3)]
            logger.error(
                "[Supervisor post-verify ESC #%d] %s lied about %s — "
                "port %d still not listening %ds after escalation. "
                "Holding escalated for +%ds before re-fire.",
                _n, agent_id, drift_key, expected_port,
                _post_verify_sleep, _extra,
            )
            if _extra > 0:
                await asyncio.sleep(_extra)
            # leave drift_counts[(agent_id, drift_key)] as-is (>= threshold)
            # so next detection IMMEDIATELY re-escalates rather than
            # re-climbing from 0.
            escalated.discard((agent_id, drift_key))
            sent_hints.pop((agent_id, drift_key), None)
        else:
            logger.info(
                "[Supervisor post-verify ESC] ✓ %s escalation "
                "resolved port %d",
                agent_id, expected_port,
            )
            # Success resets ESC counter
            drift_counts.pop((agent_id, drift_key, "esc_count"), None)

    async def _send_supervisor_task(
        agent_id: str, drift_key: str, hint: str, *, strong: bool,
    ) -> None:
        """Deliver a Supervisor warning as a regular taskboard task.

        Previously the first ``escalation_threshold-1`` hits used
        ``execute_board(context=hint)`` as a "fire-and-forget" notification.
        That call opened a second a2a streaming session to the same agent;
        the sidecar treated it as a board-processing request and spawned a
        parallel ``_execute_board`` coroutine, which then picked the next
        pending task — root cause of the observed task parallelism on
        single-agent rounds. See ``round 2ca50e7f`` postmortem.

        The fix is to always use the same path the previous escalation tier
        already used: insert a normal pending task right after the agent's
        current task. Sidecar's sequential board loop picks it up next, no
        new stream is opened, no parallel coroutines. The "strong" flag just
        switches the wording.

        Args:
            agent_id: Target agent.
            drift_key: ``port_<n>`` or ``boundary_<repo>``; used as upsert
                key so repeated detections of the same drift overwrite the
                pending task instead of pushing duplicates.
            hint: Human-readable drift description.
            strong: ``True`` once ``escalation_threshold`` hits accumulate
                — switches the description prefix from "⚠️ Supervisor 提示"
                to "⛔ Supervisor escalation" so the agent treats it as
                must-fix-first.
        """
        inst = orchestrator._agent_instances.get(agent_id)
        if not inst:
            return
        agent_url = (
            getattr(inst, "a2a_url", "")
            or getattr(inst, "url", "")
        )
        if not agent_url:
            return
        try:
            board = await orchestrator.executor.get_agent_taskboard(
                agent_url=agent_url,
            )
        except Exception:
            board = None
        after_id = None
        if isinstance(board, dict):
            after_id = board.get("current_task_id") or None
        task_id = f"supervisor-{drift_key}"
        if strong:
            description = (
                "⛔ Supervisor escalation — 之前的提示已重复多次仍未修复。"
                "请在做任何其他事情之前处理这个问题：\n\n"
                f"{hint}\n\n"
                "修复完成后继续你原本的 task 队列。"
            )
        else:
            description = (
                "⚠️ Supervisor 检测到偏差，请在当前任务完成后优先处理：\n\n"
                f"{hint}\n\n"
                "处理完成后继续你原本的 task 队列。"
            )
        task = {
            "task_id": task_id,
            "description": description,
            "status": "pending",
        }
        try:
            await orchestrator.executor.insert_tasks_to_agent(
                agent_url=agent_url, tasks=[task],
                after_task_id=after_id,
            )
            if strong:
                logger.warning(
                    "[Supervisor] ESCALATED %s for %s (after=%s)",
                    drift_key, agent_id, after_id or "<end>",
                )
            else:
                logger.info(
                    "[Supervisor] HINT %s → %s (after=%s)",
                    drift_key, agent_id, after_id or "<end>",
                )
            # v110.1: follow up later to verify agent actually fixed it
            if strong and drift_key.startswith("port_"):
                asyncio.create_task(
                    _escalate_post_verify(agent_id, drift_key),
                )
        except Exception as exc:
            logger.warning(
                "[Supervisor] insert failed for %s: %s",
                agent_id, exc,
            )

    async def _push(agent_id: str, drift_key: str, hint: str):
        loop = asyncio.get_event_loop()
        now = loop.time()
        last = sent_hints.get((agent_id, drift_key), 0)
        if now - last < cooldown_sec:
            return
        sent_hints[(agent_id, drift_key)] = now
        key = (agent_id, drift_key)
        drift_counts[key] = drift_counts.get(key, 0) + 1
        # Strong wording is reserved for port_* drifts that keep repeating;
        # everything else (and the first few hits of port_*) uses the
        # mild "hint" variant. Both go through the same insertion path,
        # so neither opens a new a2a stream.
        is_strong = (
            drift_counts[key] >= escalation_threshold
            and drift_key.startswith("port_")
            and key not in escalated
        )
        if is_strong:
            escalated.add(key)
        await _send_supervisor_task(
            agent_id, drift_key, hint, strong=is_strong,
        )

    def _listening_ports() -> dict[int, list[int]]:
        """Return {port: [pid, ...]} of actual TCP listeners.

        Tries ``ss -tlnp`` first.  The orchestrator image has
        historically lacked ``ss``, in which case subprocess returns
        empty stdout (not an exception) and we fall back to a pure
        socket probe: try to bind each plausible port; if bind fails
        with EADDRINUSE, something is listening.
        """
        import subprocess
        out = ""
        try:
            r = subprocess.run(
                ["ss", "-tlnp"],
                capture_output=True, text=True, timeout=5,
            )
            if r.returncode == 0:
                out = r.stdout
        except Exception:
            out = ""
        ports: dict[int, list[int]] = {}
        if out:
            for line in out.splitlines()[1:]:
                parts = line.split()
                if len(parts) < 4:
                    continue
                addr = parts[3]
                if ":" not in addr:
                    continue
                try:
                    port = int(addr.rsplit(":", 1)[1])
                except ValueError:
                    continue
                pids = []
                m = line.find("pid=")
                while m != -1:
                    end = line.find(",", m)
                    end = end if end != -1 else line.find(")", m)
                    try:
                        pids.append(int(line[m + 4:end]))
                    except ValueError:
                        pass
                    m = line.find("pid=", m + 1)
                ports.setdefault(port, []).extend(pids)
            return ports
        # Fallback: bind-probe common app ports
        import socket
        for p in list(range(3000, 3010)) + list(range(5170, 5180)) + [
            8000, 8080, 8081, 8100, 8888, 9000, 9001,
        ]:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                s.bind(("127.0.0.1", p))
            except OSError:
                ports.setdefault(p, [])
            finally:
                s.close()
        return ports

    def _detect_drifts() -> list[tuple[str, str, str]]:
        """Return [(agent_id, drift_key, hint), ...]."""
        drifts: list[tuple[str, str, str]] = []

        # Rule 1: port drift
        svc_path = os.path.join(
            orchestrator._shared_dir, "services.json",
        )
        try:
            with open(svc_path, encoding="utf-8") as f:
                svc_data = json.load(f)
        except Exception:
            svc_data = {}
        services = svc_data.get("services", {}) if isinstance(
            svc_data, dict,
        ) else {}
        actual_ports = _listening_ports()

        def _socket_probe(port: int) -> bool:
            import socket as _s
            sock = _s.socket(_s.AF_INET, _s.SOCK_STREAM)
            sock.settimeout(0.5)
            try:
                return sock.connect_ex(("127.0.0.1", port)) == 0
            except OSError:
                return False
            finally:
                sock.close()

        for svc_name, svc in services.items():
            if not isinstance(svc, dict):
                continue
            expected = svc.get("port")
            agents = svc.get("agents", [])
            if not expected or not agents:
                continue
            if expected in actual_ports:
                continue
            if _socket_probe(expected):
                actual_ports.setdefault(expected, [])
                continue
            candidates = [
                p for p in actual_ports
                if 3000 <= p <= 9999
                and not (48000 <= p <= 48999)
                and _socket_probe(p)
            ]
            wrong_port = candidates[0] if candidates else None
            for aid in agents:
                # v113 fix: skip UI/design agents — they don't run services.
                # R5.5 cowrite grants UI push access to frontend repo, which
                # puts them in services.json.frontend.agents; but they never
                # start the server, so flagging them for port drift is a
                # false positive (not a service runner).
                _inst = orchestrator._agent_instances.get(aid)
                _role = (getattr(_inst, "role", "") or "").lower()
                if any(k in _role for k in (
                    "ui", "设计", "designer", "design",
                )):
                    logger.debug(
                        "[Supervisor] skip port drift for %s "
                        "(role=%s, not a service runner)",
                        aid, _role,
                    )
                    continue
                if wrong_port:
                    hint = (
                        f"⚠️ 端口漂移：你的服务跑在 {wrong_port}，"
                        f"但 /workspace/shared/services.json 约定 "
                        f"{svc_name} 在端口 {expected}。"
                        f"请 `fuser -k {wrong_port}/tcp` 杀掉，"
                        f"修改配置使服务在 {expected} 启动。"
                        f"前端会调 http://localhost:{expected}，"
                        f"端口不对 = 前后端无法对接。"
                    )
                else:
                    hint = (
                        f"⚠️ 服务未启动：你负责的 {svc_name} "
                        f"应在端口 {expected} 监听，但当前无监听。"
                        f"请启动服务并 curl 验证。"
                    )
                drifts.append((
                    aid, f"port_{expected}", hint,
                ))

        # Rule 2: boundary violation — agent modified files outside
        # its assigned repos.
        import subprocess
        repos_list = []
        orig = orchestrator.config.get("_original_consensus") or {}
        repos_list = orig.get("repos", []) or []
        # Build: agent_id → set of assigned repo names
        agent_to_repos: dict[str, set[str]] = {}
        all_repo_names: set[str] = set()
        for repo in repos_list:
            if not isinstance(repo, dict):
                continue
            name = repo.get("name", "")
            if not name:
                continue
            all_repo_names.add(name)
            for aid in repo.get("agents", []):
                agent_to_repos.setdefault(aid, set()).add(name)

        for aid, my_repos in agent_to_repos.items():
            if not my_repos:
                continue
            agent_dir = f"/workspace/agent-{aid}"
            if not os.path.isdir(agent_dir):
                continue
            for repo_name in my_repos:
                repo_path = os.path.join(agent_dir, repo_name)
                if not os.path.isdir(
                    os.path.join(repo_path, ".git"),
                ):
                    continue
                try:
                    # Files modified since last commit + staged + untracked
                    out = subprocess.run(
                        ["git", "status", "--porcelain"],
                        cwd=repo_path, capture_output=True,
                        text=True, timeout=5,
                    ).stdout
                except Exception:
                    continue
                # Files touched by this agent in this repo workspace
                changed = []
                for line in out.splitlines():
                    parts = line.strip().split(None, 1)
                    if len(parts) == 2:
                        changed.append(parts[1])
                # An agent working in repo_path shouldn't modify
                # files that belong to OTHER repos.  But since they're
                # in their own clone of repo_name, all files are OK
                # unless they traverse up.  Real boundary violations
                # come from writing to shared paths or wrong sub-
                # directories.  Check: any changed path contains
                # another repo name as a path component.
                other_repos = all_repo_names - my_repos
                violations = []
                for f in changed:
                    parts = f.strip("/").split("/")
                    if any(p in other_repos for p in parts):
                        violations.append(f)
                if violations:
                    drifts.append((
                        aid, f"boundary_{repo_name}",
                        f"⚠️ 越界修改：你在 {repo_name} 中修改了 "
                        f"{violations[:3]}（这些路径属于其他仓库 "
                        f"{other_repos}）。"
                        f"请撤销这些修改，只改属于 {my_repos} 的文件。"
                    ))
        return drifts

    try:
        while True:
            await asyncio.sleep(poll_interval)
            try:
                drifts = _detect_drifts()
                for aid, key, hint in drifts:
                    await _push(aid, key, hint)
            except Exception:
                logger.exception("[Supervisor] detect error")
    except asyncio.CancelledError:
        pass
    except Exception:
        logger.exception("[Supervisor] Fatal error")
    finally:
        # No worker queues to drain — hints are delivered synchronously
        # via insert_tasks_to_agent now, so there is no background state
        # that needs explicit shutdown.
        return


def _upload_log_to_oss(log_file: str, round_id: str) -> None:
    """Upload orchestrator log file to OSS for persistence."""
    if not os.path.isfile(log_file):
        return
    try:
        import oss2
        ak = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_ID", "")
        sk = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_SECRET", "")
        if not ak or not sk:
            return
        ep = os.environ.get(
            "OSS_ENDPOINT", "oss-cn-hangzhou-internal.aliyuncs.com",
        )
        bucket_name = os.environ.get("OSS_BUCKET", "pro-hive")
        auth = oss2.Auth(ak, sk)
        bucket = oss2.Bucket(auth, ep, bucket_name)
        key = f"logs/{round_id}/orchestrator.log"
        bucket.put_object_from_file(key, log_file)
        logger.debug("Log uploaded to OSS: %s", key)
    except Exception:
        pass  # Best-effort, don't fail the orchestrator


async def _v115_check_and_refresh_token() -> None:
    """v115-4b: Preemptively refresh BACKEND_AUTH_TOKEN if age > 1.5h.

    Called at orchestrator startup and hourly in main loop.
    Writes new token back to os.environ and persists to
    /etc/hivecore-celery-extra.env for container restarts
    (best-effort, ignores PermissionError).
    """
    import time as _time_mod
    try:
        import httpx
    except ImportError:
        logger.debug("[v115-4b] httpx not available, skip token refresh")
        return
    tok = os.environ.get("BACKEND_AUTH_TOKEN", "")
    backend_url = os.environ.get("BACKEND_API_URL", "")
    if not tok or not backend_url:
        return
    try:
        ts_b62 = tok.split(":")[1]
        # Django base62 alphabet (uppercase before lowercase)
        alphabet = (
            "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
            "abcdefghijklmnopqrstuvwxyz"
        )
        ts = 0
        for ch in ts_b62:
            ts = ts * 62 + alphabet.index(ch)
        age_sec = _time_mod.time() - ts
        if age_sec < 5400:  # < 1.5h
            return
        logger.warning(
            "[v115-4b] BACKEND_AUTH_TOKEN age %.1fh, "
            "refreshing preemptively",
            age_sec / 3600,
        )
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                f"{backend_url.rstrip('/')}/api/v1/internal/tokens/refresh",
                headers={"Authorization": f"Bearer {tok}"},
                timeout=30.0,
            )
        if resp.status_code == 200:
            data = resp.json()
            new_tok = data.get("token", "")
            if new_tok:
                os.environ["BACKEND_AUTH_TOKEN"] = new_tok
                logger.info(
                    "[v115-4b] token refreshed successfully, len=%d",
                    len(new_tok),
                )
                # Persist for container restart (best-effort)
                try:
                    with open(
                        "/etc/hivecore-celery-extra.env", "a",
                    ) as _f:
                        _f.write(
                            f"\nBACKEND_AUTH_TOKEN={new_tok}\n"
                        )
                except (PermissionError, OSError) as _pe:
                    logger.debug(
                        "[v115-4b] persist skipped: %s", _pe,
                    )
        else:
            logger.warning(
                "[v115-4b] refresh failed: HTTP %d body=%s",
                resp.status_code,
                resp.text[:200] if hasattr(resp, "text") else "",
            )
    except (ValueError, IndexError) as _de:
        logger.debug("[v115-4b] token decode failed: %s", _de)
    except Exception as _e:
        logger.warning("[v115-4b] refresh exception: %s", _e)


async def _scan_live_routes_v116(
    agents: dict, shared_dir: str = "/workspace/shared",
) -> dict:
    """v116-3a: scan each agent's declared routes + runtime liveness.

    Writes result to {shared_dir}/agent_states.json for frontend prompt
    injection. Goal: break the 'blind mock' pattern where frontend
    cannot verify if backend APIs are live.
    """
    import os as _os, re as _re, json as _json
    try:
        import httpx
    except ImportError:
        logger.debug("[v116-3a] httpx not available, skip")
        return {}
    state: dict = {}
    for agent_id, agent_info in (agents or {}).items():
        port = None
        workspace = None
        if isinstance(agent_info, dict):
            port = agent_info.get("port")
            workspace = agent_info.get("workspace")
        if not workspace:
            workspace = f"/workspace/agent-{agent_id}"
        # Scan source for declared routes (multi-lang regex)
        routes_declared: list = []
        if _os.path.isdir(workspace):
            route_patterns = [
                # Express/Koa: app.get("/api/..."), router.get("/api/...")
                _re.compile(
                    r"""(?:app|router)\s*\.\s*\w+\s*\(\s*['"](/api/[^'"?\s]+)"""
                ),
                # FastAPI: @app.get("/api/..."), @router.get(...)
                _re.compile(
                    r"""@\w+\.\w+\s*\(\s*['"](/api/[^'"?\s]+)"""
                ),
                # Go: r.GET("/api/...")
                _re.compile(
                    r"""r\s*\.\s*(?:GET|POST|PUT|DELETE|PATCH)\s*\(\s*['"](/api/[^'"?\s]+)"""
                ),
            ]
            skip_dirs = ("node_modules", ".git", "dist", "build", "target")
            for root, _, files in _os.walk(workspace):
                if any(sd in root.split(_os.sep) for sd in skip_dirs):
                    continue
                for fn in files:
                    if not fn.endswith((".ts", ".tsx", ".py", ".js", ".go", ".rs")):
                        continue
                    try:
                        with open(_os.path.join(root, fn), encoding="utf-8") as f:
                            txt = f.read()
                    except Exception:
                        continue
                    for rx in route_patterns:
                        for m in rx.finditer(txt):
                            routes_declared.append(m.group(1))
        # Runtime liveness (best-effort, short timeout)
        live = False
        if port:
            try:
                async with httpx.AsyncClient(timeout=2) as client:
                    r = await client.get(
                        f"http://127.0.0.1:{port}/health",
                    )
                    live = r.status_code < 500
            except Exception:
                try:
                    async with httpx.AsyncClient(timeout=2) as client:
                        r = await client.get(f"http://127.0.0.1:{port}/")
                        live = r.status_code < 500
                except Exception:
                    live = False
        state[agent_id] = {
            "port": port,
            "running": live,
            "routes_declared": sorted(set(routes_declared)),
        }
    # Persist
    try:
        _os.makedirs(shared_dir, exist_ok=True)
        out_path = _os.path.join(shared_dir, "agent_states.json")
        with open(out_path, "w", encoding="utf-8") as f:
            _json.dump(state, f, indent=2, ensure_ascii=False)
        logger.info(
            "[v116-3a] live-state broadcast: %d agents, %d total declared "
            "routes, %d live",
            len(state),
            sum(len(s.get("routes_declared") or []) for s in state.values()),
            sum(1 for s in state.values() if s.get("running")),
        )
    except Exception as e:
        logger.debug("[v116-3a] write agent_states.json failed: %s", e)
    return state


async def main() -> int:
    """Main entry point for container orchestration."""
    # v139 — install async log listener BEFORE first logger call so
    # the rest of the run is decoupled from stdout back-pressure.
    # Also enable asyncio debug to surface slow callbacks (>1s) which
    # are the canonical sign of a coroutine performing sync I/O on
    # the event loop thread.
    try:
        _install_async_log_listener()
    except Exception as exc:  # pylint: disable=broad-except
        # If install fails, fall back to default logging silently —
        # we never want to crash main() over diagnostics.
        sys.stderr.write(f"[v139] async log install failed: {exc}\n")

    try:
        loop = asyncio.get_event_loop()
        loop.set_debug(True)
        loop.slow_callback_duration = 1.0  # warn on >1s callbacks
    except Exception:
        pass

    _start_event_loop_stall_detector()

    logger.info("Container Orchestrator starting (v139 instrumentation)...")

    # ── Persist logs to file (OSS upload deprecated in v98+) ────
    # Previously logs were rsynced to OSS every 5min ("upload") for
    # post-mortem — but this caused stale/false-hang observations
    # because a 60s upload lag on verbose playwright MCP traces made
    # external monitors think the orchestrator was stuck.  Since
    # ECI DescribeContainerLog surfaces stdout/stderr in real time,
    # OSS upload is no longer the source of truth: monitors must use
    # `aliyun eci DescribeContainerLog` directly.  Keep the local
    # file at /tmp/orchestrator.log for in-container inspection.
    _log_file = "/tmp/orchestrator.log"
    _file_handler = logging.FileHandler(_log_file, encoding="utf-8")
    _file_handler.setLevel(logging.DEBUG)
    _file_handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(message)s",
    ))
    # v139: route file handler through QueueListener (already running)
    # so file IO also doesn't block the event loop.
    if v139_log_listener is not None:
        v139_log_listener.handlers = (
            *v139_log_listener.handlers, _file_handler,
        )
    else:
        logging.getLogger().addHandler(_file_handler)

    # ── Install PostToolUse hook for MCP tool result logging ──
    # Must be done here (not in start.sh) because hot-code update
    # replaces Python files but the running start.sh is from the
    # Docker image and never re-executes.
    _install_mcp_hooks()

    # v115-4b: preemptive token refresh on startup
    await _v115_check_and_refresh_token()

    config = _load_config()
    orchestrator = ContainerOrchestrator(config)
    try:
        result = await orchestrator.run()
    finally:
        # End-of-life signal: any task still in_progress when the
        # orchestrator exits gets a cancel/fail dual-write so the
        # WorkSpace gantt doesn't show a forever-growing bar.  Runs
        # whether run() returned normally, raised, or was cancelled.
        try:
            await orchestrator._flush_pending_task_status()
        except Exception:
            logger.warning(
                "Exit-time task-status flush failed", exc_info=True,
            )

    # OSS log upload deprecated: ECI DescribeContainerLog + local
    # /tmp/orchestrator.log are the sources of truth.

    # Close observability JSONL before upload
    orchestrator.sse.close_jsonl()

    # Upload final result to cloud storage
    orchestrator._upload_final_result(result)

    # Also write to local file for debugging
    result_path = "/workspace/result.json"
    try:
        serializable = {
            k: v for k, v in result.items()
            if k != "outputs"
        }
        serializable["outputs_summary"] = [
            {
                "node_id": o.get("node_id"),
                "agent_role": o.get("agent_role"),
                "success": o.get("success"),
                "error": o.get("error", "")[:200],
            }
            for o in result.get("outputs", [])
        ]
        with open(result_path, "w", encoding="utf-8") as f:
            json.dump(serializable, f, indent=2, default=str)
        logger.info("Result written to %s", result_path)
    except Exception as exc:
        logger.warning("Failed to write result file: %s", exc)

    # Notify backend via webhook callback (replaces Celery polling).
    # Must happen BEFORE preview keepalive loop (which blocks forever).
    preview_ready = False
    if result["success"]:
        logger.info("Execution completed successfully: %s", result["summary"])
        preview_ready = _check_preview_needed()
    else:
        logger.error("Execution failed: %s", result["summary"])

    _notify_orchestration_complete(orchestrator, result, preview_ready)

    # Enter preview keepalive if needed (blocks until SIGTERM)
    if result["success"]:
        await _preview_keepalive_if_needed(orchestrator)

    # ── Standby mode: keep container alive for re-acceptance ──
    if os.environ.get("KEEP_ALIVE", "").lower() in ("1", "true", "yes"):
        await _standby_server(orchestrator)

    return 0 if result["success"] else 1


async def _standby_server(orchestrator: ContainerOrchestrator) -> None:
    """Keep container alive with a simple HTTP server for re-acceptance.

    Endpoints:
        GET  /status          — current state
        POST /re-accept       — hot-update code + re-run acceptance only
        POST /shutdown        — exit standby
    """
    from aiohttp import web

    async def handle_status(request: web.Request) -> web.Response:
        return web.json_response({
            "status": "standby",
            "delivery_dir": orchestrator.workspace.repo_dir,
            "shared_dir": orchestrator._shared_dir,
        })

    async def handle_re_accept(request: web.Request) -> web.Response:
        """Hot-update code bundle, then re-run acceptance only."""
        logger.info("[Standby] Re-acceptance triggered")

        # Hot-update code from OSS
        bundle_url = os.environ.get("CODE_BUNDLE_URL", "")
        if bundle_url:
            logger.info("[Standby] Downloading code bundle: %s", bundle_url[:80])
            proc = await asyncio.create_subprocess_shell(
                f'curl -sfL -o /tmp/_hot.tar.gz "{bundle_url}" '
                f"&& sudo tar xzf /tmp/_hot.tar.gz -C /opt "
                f"&& rm -f /tmp/_hot.tar.gz",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await proc.communicate()
            if proc.returncode == 0:
                logger.info("[Standby] Code bundle applied")
                # Reimport acceptance module with fresh code
                import importlib
                from orchestration import _acceptance
                importlib.reload(_acceptance)
            else:
                logger.warning("[Standby] Code bundle download failed")

        # Re-run acceptance
        try:
            llm_config = orchestrator.config.get("llm_config", {})
            acceptance_cfg = orchestrator.config.get(
                "acceptance_llm_config", {}
            )
            if acceptance_cfg.get("anthropic_api_key"):
                llm_config = {**llm_config, **acceptance_cfg}

            # Re-start services if needed
            svc_url, _ = await orchestrator._start_services()
            result = await orchestrator._run_acceptance(
                llm_config, service_url=svc_url,
            )
            logger.info(
                "[Standby] Re-acceptance result: score=%.0f%%, status=%s",
                result.get("score", 0) * 100,
                result.get("status", "?"),
            )
            return web.json_response(result, dumps=lambda x: json.dumps(
                x, ensure_ascii=False, default=str,
            ))
        except Exception as exc:
            logger.error("[Standby] Re-acceptance failed: %s", exc)
            return web.json_response(
                {"error": str(exc)}, status=500,
            )

    async def handle_diag_playwright(request: web.Request) -> web.Response:
        """Run Playwright diagnostic: test if Chromium can launch."""
        import asyncio as _aio
        env = {
            **os.environ,
            "PLAYWRIGHT_BROWSERS_PATH": "/opt/playwright-browsers",
            "NODE_PATH": "/usr/local/lib/node_modules",
        }
        # Test 1: direct Playwright launch
        script = (
            'const {chromium}=require("playwright");'
            '(async()=>{try{'
            'const b=await chromium.launch({headless:true});'
            'const p=await b.newPage();'
            'await p.goto("data:text/html,<h1>test</h1>");'
            'const t=await p.title();'
            'console.log(JSON.stringify({ok:true,title:t}));'
            'await b.close();}catch(e){'
            'console.log(JSON.stringify({ok:false,error:e.message}));'
            '}})()'
        )
        proc = await _aio.create_subprocess_exec(
            "node", "-e", script,
            stdout=_aio.subprocess.PIPE,
            stderr=_aio.subprocess.PIPE,
            env=env,
        )
        out, err = await _aio.wait_for(proc.communicate(), timeout=30)
        direct = out.decode()[:500]
        direct_err = err.decode()[:500]

        # Test 2: MCP server start + JSON-RPC init
        mcp_proc = await _aio.create_subprocess_exec(
            "npx", "@playwright/mcp", "--headless",
            stdin=_aio.subprocess.PIPE,
            stdout=_aio.subprocess.PIPE,
            stderr=_aio.subprocess.PIPE,
            env=env,
        )
        # Send JSON-RPC initialize
        init_msg = (
            '{"jsonrpc":"2.0","id":1,"method":"initialize",'
            '"params":{"protocolVersion":"2024-11-05",'
            '"capabilities":{},"clientInfo":{"name":"diag"}}}\n'
        )
        try:
            mcp_proc.stdin.write(init_msg.encode())
            await mcp_proc.stdin.drain()
            mcp_out = await _aio.wait_for(
                mcp_proc.stdout.readline(), timeout=15,
            )
            mcp_result = mcp_out.decode()[:500]
        except Exception as e:
            mcp_result = f"error: {e}"
        finally:
            mcp_proc.kill()

        return web.json_response({
            "direct_playwright": direct,
            "direct_stderr": direct_err,
            "mcp_init": mcp_result,
        })

    async def handle_shutdown(request: web.Request) -> web.Response:
        logger.info("[Standby] Shutdown requested")
        raise web.GracefulExit()

    app = web.Application()
    app.router.add_get("/status", handle_status)
    app.router.add_post("/re-accept", handle_re_accept)
    app.router.add_get("/diag/playwright", handle_diag_playwright)
    app.router.add_post("/shutdown", handle_shutdown)

    port = 9999
    logger.info(
        "[Standby] Container staying alive on port %d. "
        "POST /re-accept to re-run acceptance with fresh code. "
        "POST /shutdown to exit.",
        port,
    )
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()

    # Sleep forever until shutdown
    try:
        while True:
            await asyncio.sleep(3600)
    except (web.GracefulExit, asyncio.CancelledError):
        pass
    finally:
        await runner.cleanup()


def _check_preview_needed() -> bool:
    """Check if a preview service is running without entering keepalive.

    Returns:
        True if a non-static preview service is detected.
    """
    manifest = _read_startup_manifest()
    if not manifest:
        return False
    project_type = manifest.get("project_type", "")
    return project_type not in ("static", "none", "")


def _read_startup_manifest() -> dict | None:
    """Read the startup manifest written by agents.

    Searches for both the legacy single ``startup_manifest.json`` and
    per-agent ``startup_*.json`` fragments, merging their services
    arrays into one manifest.

    Returns:
        `dict | None`:
            Parsed manifest with merged services, or None if not found.
    """
    import glob as _glob

    shared_dir = "/workspace/shared"
    all_services: list[dict] = []
    found_manifest: dict | None = None

    # 1. Per-agent fragments: startup_*.json (most common)
    for fpath in sorted(_glob.glob(os.path.join(shared_dir, "startup_*.json"))):
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                data = json.loads(f.read())
            if found_manifest is None:
                found_manifest = data
            for svc in data.get("services", []):
                all_services.append(svc)
        except (json.JSONDecodeError, OSError):
            continue

    # 2. Legacy single manifest
    legacy_path = os.path.join(shared_dir, "startup_manifest.json")
    try:
        with open(legacy_path, "r", encoding="utf-8") as f:
            data = json.loads(f.read())
        if found_manifest is None:
            found_manifest = data
        for svc in data.get("services", []):
            if svc not in all_services:
                all_services.append(svc)
    except (FileNotFoundError, json.JSONDecodeError):
        pass

    # 3. Delivery dir manifest
    delivery_manifest = "/workspace/delivery/startup_manifest.json"
    try:
        with open(delivery_manifest, "r", encoding="utf-8") as f:
            data = json.loads(f.read())
        if found_manifest is None:
            found_manifest = data
        for svc in data.get("services", []):
            if svc not in all_services:
                all_services.append(svc)
    except (FileNotFoundError, json.JSONDecodeError):
        pass

    # 4. Per-repo manifests at any depth under /workspace/.
    # Observed layouts in production:
    #   - /workspace/delivery/<repo>/startup_manifest.json
    #     (multi-repo projects with the delivery clone — project 731)
    #   - /workspace/<repo>/startup_manifest.json
    #     (single-repo projects checked out directly — project 714)
    # Without this glob, _preview_keepalive_if_needed falsely reports
    # "No startup manifest, skipping" and the container drops into the
    # Standby loop instead of the PreviewKeepAlive consumer — leaving
    # the PreviewSession stuck on status=building.
    # We probe one and two levels deep; node_modules / .git / _logs
    # do not contain startup_manifest.json, so spurious hits are nil.
    extra_globs = [
        "/workspace/*/startup_manifest.json",
        "/workspace/*/*/startup_manifest.json",
    ]
    seen_paths = {legacy_path, delivery_manifest}
    for pattern in extra_globs:
        for fpath in sorted(_glob.glob(pattern)):
            if fpath in seen_paths:
                continue
            seen_paths.add(fpath)
            try:
                with open(fpath, "r", encoding="utf-8") as f:
                    data = json.loads(f.read())
                if found_manifest is None:
                    found_manifest = data
                for svc in data.get("services", []):
                    if svc not in all_services:
                        all_services.append(svc)
            except (FileNotFoundError, json.JSONDecodeError, OSError):
                continue

    if found_manifest is None:
        return None

    # Merge services and infer project_type if missing
    found_manifest["services"] = all_services
    if not found_manifest.get("project_type") and all_services:
        found_manifest["project_type"] = "frontend"

    return found_manifest


def _parse_services_from_manifest(
    manifest: dict,
) -> list[dict]:
    """Parse and liveness-probe services declared in the manifest.

    Returns a list of service dicts shaped for the backend
    ``/preview/container-ready/`` payload.  Each item has at least:

    - ``name``: agent-declared name
    - ``type``: ``"frontend"`` | ``"backend"``
    - ``slug``: URL slug (derived or declared)
    - ``label``: human-readable label
    - ``port``: liveness-verified port
    - ``is_primary``: whether this is the primary frontend
    - ``metadata``: dict with ``credentials``, ``description`` etc.

    The orchestrator does **no** name-based or port-based
    classification — agents are expected to declare ``type`` and
    ``slug`` in the manifest.  Services without ``type`` are
    dropped with a warning.

    Liveness check: the declared port is TCP-probed.  Dead services
    are skipped.

    Args:
        manifest: The startup manifest dict.

    Returns:
        List of service dicts ready for the backend payload.
    """
    import socket

    services_in: list[dict] = manifest.get("services", []) or []
    if not services_in:
        logger.warning(
            "[ParseServices] No services in manifest",
        )
        return []

    def _is_alive(port: int) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError:
            return False

    def _slugify(s: str) -> str:
        """Convert arbitrary string to URL-safe slug (lowercase hex/alnum)."""
        import re as _re

        out = _re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")
        return out or "svc"

    out: list[dict] = []
    seen_slugs: set[str] = set()
    primary_set = False
    for svc in services_in:
        port = int(svc.get("port", 0) or 0)
        if not port:
            continue
        name = (svc.get("name") or "").strip()
        svc_type = (svc.get("type") or "").strip().lower()
        if svc_type not in ("frontend", "backend"):
            logger.warning(
                "[ParseServices] service '%s' has no valid 'type' "
                "(got %r); skipping",
                name or port, svc.get("type"),
            )
            continue

        if not _is_alive(port):
            logger.warning(
                "[ParseServices] %s '%s' port %d not alive, dropping",
                svc_type, name, port,
            )
            continue

        # Slug: declared or derived from name
        slug = (svc.get("slug") or "").strip().lower()
        if not slug:
            slug = _slugify(name)
        # Ensure uniqueness within this manifest
        base_slug = slug
        i = 2
        while slug in seen_slugs:
            slug = f"{base_slug}-{i}"
            i += 1
        seen_slugs.add(slug)

        is_primary = bool(svc.get("is_primary", False))
        if svc_type == "frontend" and is_primary:
            if primary_set:
                # Only one primary allowed
                is_primary = False
            else:
                primary_set = True

        metadata = {
            "description": svc.get("description", ""),
            "credentials": svc.get("credentials", []),
            "entry_paths": svc.get("entry_paths", []),
        }
        # Drop empty metadata keys
        metadata = {k: v for k, v in metadata.items() if v}

        out.append({
            "name": name or slug,
            "type": svc_type,
            "slug": slug,
            "label": svc.get("label", "") or name or slug,
            "port": port,
            "is_primary": is_primary,
            "metadata": metadata,
        })

    # If no frontend was marked primary, promote the first one
    if not primary_set:
        for svc in out:
            if svc["type"] == "frontend":
                svc["is_primary"] = True
                break

    logger.info(
        "[ParseServices] %d service(s) parsed: %s",
        len(out),
        [f"{s['slug']}/{s['type']}:{s['port']}" for s in out],
    )
    return out


_FRONTEND_FRAMEWORK_KEYS = (
    "react", "vite", "vue", "next", "nuxt", "svelte", "angular",
    "remix", "preact", "solid", "astro",
)


def _build_services_from_consensus(
    shared_dir: str,
    manifest: dict,
) -> list[dict]:
    """v147 — Build PreviewService payload from ``services.json``.

    Consensus stage (R5 round-table) writes
    ``/workspace/shared/services.json`` as the **authoritative port
    contract**: every framework + port + agent is declared there.
    Earlier behaviour relied on ``_read_startup_manifest()`` which
    only saw whatever ``startup_<agent>.json`` fragments agents
    happened to write — frontends that forgot the fragment (round
    28c72881 v146 R2) had their service silently dropped, the
    Caddyfile lost its primary ``host p{prefix}.ones.yisuitec.com``
    entry, and the public preview URL stayed 404.

    Reading services.json directly removes that dependency on
    agent-side bookkeeping.  ``startup_*.json`` is still consulted
    via ``manifest`` for **optional metadata enrichment** (label,
    credentials, description).

    Returns ``[]`` if services.json is absent / empty / malformed —
    caller should fall back to ``_parse_services_from_manifest``.
    """
    import socket

    svc_path = os.path.join(shared_dir, "services.json")
    if not os.path.exists(svc_path):
        logger.info(
            "[v147 ServicesJson] %s missing — falling back to startup manifest",
            svc_path,
        )
        return []
    try:
        with open(svc_path, "r", encoding="utf-8") as f:
            sj = json.load(f)
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("[v147 ServicesJson] read failed: %s", exc)
        return []

    services_map = sj.get("services") if isinstance(sj, dict) else None
    if not isinstance(services_map, dict) or not services_map:
        logger.warning(
            "[v147 ServicesJson] no 'services' dict — falling back",
        )
        return []

    def _is_alive(port: int) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError:
            return False

    def _slugify(s: str) -> str:
        import re as _re
        out = _re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")
        return out or "svc"

    # Index manifest startup fragments by port for metadata enrichment.
    # Each entry: {port: {label, description, credentials, ...}}
    manifest_by_port: dict[int, dict] = {}
    for ms in (manifest.get("services") or []):
        try:
            manifest_by_port[int(ms.get("port", 0) or 0)] = ms
        except (TypeError, ValueError):
            continue

    out: list[dict] = []
    seen_slugs: set[str] = set()
    primary_set = False
    for name, meta in services_map.items():
        port = int(meta.get("port", 0) or 0)
        if not port:
            continue
        if not _is_alive(port):
            logger.warning(
                "[v147 ServicesJson] '%s' port %d not alive, dropping",
                name, port,
            )
            continue
        framework = (meta.get("framework", "") or "").lower()
        is_frontend = any(k in framework for k in _FRONTEND_FRAMEWORK_KEYS)
        svc_type = "frontend" if is_frontend else "backend"

        # Prefer manifest's slug if same port; else slugify name.
        manifest_meta = manifest_by_port.get(port, {})
        slug = (manifest_meta.get("slug") or "").strip().lower()
        if not slug:
            # default slugs: tasks for primary frontend, api for backend
            if is_frontend and not primary_set:
                slug = "tasks"
            else:
                slug = "api" if not is_frontend else _slugify(name)
        # Uniqueness within this round
        base_slug = slug
        i = 2
        while slug in seen_slugs:
            slug = f"{base_slug}-{i}"
            i += 1
        seen_slugs.add(slug)

        is_primary = is_frontend and not primary_set
        if is_primary:
            primary_set = True

        metadata: dict = {
            "framework": meta.get("framework", ""),
            "agents": meta.get("agents", []),
        }
        # Enrich from startup_*.json if present
        for k in ("description", "credentials", "entry_paths"):
            v = manifest_meta.get(k)
            if v:
                metadata[k] = v
        # Drop empty
        metadata = {k: v for k, v in metadata.items() if v}

        out.append({
            "name": manifest_meta.get("name", "") or name,
            "type": svc_type,
            "slug": slug,
            "label": (
                manifest_meta.get("label", "")
                or ("前端" if is_frontend else "后端 API")
            ),
            "port": port,
            "is_primary": is_primary,
            "metadata": metadata,
        })

    logger.info(
        "[v147 ServicesJson] %d service(s) from consensus: %s",
        len(out),
        [f"{s['slug']}/{s['type']}:{s['port']}" for s in out],
    )
    return out


async def _notify_preview_ready(
    orchestrator: ContainerOrchestrator,
    manifest: dict,
) -> bool:
    """Notify the backend that preview service is running.

    Posts to the ``/api/v1/execution/preview/container-ready/``
    endpoint so the backend can create a PreviewSession with the
    container's public IP.

    Args:
        orchestrator: The orchestrator instance (has config + api URL).
        manifest (`dict`): Startup manifest from self-test.

    Returns:
        `bool`: True if notification succeeded.
    """
    import re
    import urllib.request
    import urllib.error

    backend_url = orchestrator.config.get(
        "backend_api_url",
        os.environ.get("BACKEND_API_URL", ""),
    )
    if not backend_url:
        logger.warning("[PreviewKeepAlive] No BACKEND_API_URL, cannot notify")
        return False

    # Extract port from service_url (e.g. http://localhost:3003 → 3003)
    service_url = manifest.get("service_url", "")
    port_match = re.search(r":(\d+)", service_url)
    service_port = int(port_match.group(1)) if port_match else 8081

    # v147 — prefer consensus services.json (authoritative port
    # contract written at R5 round-table) over startup_*.json
    # fragments which depend on every agent remembering to write
    # them.  Round 28c72881 RCA: frontend agent didn't write its
    # fragment after R2 fix, frontend service was silently
    # dropped, primary Caddyfile entry never generated, public
    # preview URL stayed 404.
    parsed_services = _build_services_from_consensus(
        "/workspace/shared", manifest,
    )
    if not parsed_services:
        # Fallback: legacy path (may miss services if agents didn't
        # write fragments, but better than nothing).
        parsed_services = _parse_services_from_manifest(manifest)

    payload = json.dumps({
        "execution_round_id": orchestrator.execution_round_id,
        "service_port": service_port,
        "services": parsed_services,
        "project_type": manifest.get("project_type", "frontend"),
        "service_url": service_url,
    }).encode("utf-8")

    url = f"{backend_url.rstrip('/')}/api/v1/execution/preview/container-ready/"
    auth_token = orchestrator.config.get(
        "backend_auth_token",
        os.environ.get("BACKEND_AUTH_TOKEN", ""),
    )
    headers = {
        "Content-Type": "application/json",
    }
    if auth_token:
        headers["Authorization"] = f"Bearer {auth_token}"

    try:
        req = urllib.request.Request(url, data=payload, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as resp:
            logger.info(
                "[PreviewKeepAlive] Notified backend: %s (status %d)",
                url, resp.status,
            )
            return resp.status < 400
    except Exception as exc:
        logger.warning("[PreviewKeepAlive] Failed to notify backend: %s", exc)
        return False


async def _preview_command_consumer(
    orchestrator: ContainerOrchestrator,
    shutdown: asyncio.Event,
) -> None:
    """Consume commands from Redis queue during preview keepalive.

    Listens on ``claudecode:tasks:{project_id}:{eci_id}`` for commands
    sent by the backend (preview build, extend, stop, etc.).

    Args:
        orchestrator: The orchestrator instance.
        shutdown: Event to signal graceful exit.
    """
    redis_url = orchestrator.sse._redis_url
    if not redis_url:
        logger.warning("[PreviewConsumer] No REDIS_URL, cannot consume commands")
        return

    execution_round_id = orchestrator.execution_round_id or os.environ.get(
        "EXECUTION_ROUND_ID", ""
    )
    project_id = orchestrator.project_id or os.environ.get("PROJECT_ID", "")

    # Primary queue: keyed by execution_round_id (always available in container)
    queues = []
    if execution_round_id:
        queues.append(f"preview:commands:{execution_round_id}")

    # Secondary: legacy project-based queues for backward compat
    if project_id:
        queues.append(f"claudecode:tasks:{project_id}")

    if not queues:
        logger.warning("[PreviewConsumer] Cannot determine queue name")
        return

    logger.info("[PreviewConsumer] Listening on queues: %s", queues)

    try:
        import redis as _redis

        r = _redis.from_url(redis_url, decode_responses=True)
    except Exception as exc:
        logger.error("[PreviewConsumer] Redis connect failed: %s", exc)
        return

    while not shutdown.is_set():
        try:
            # BRPOP with 5s timeout so we can check shutdown regularly
            result = await asyncio.to_thread(r.brpop, queues, timeout=5)
            if result is None:
                # v115-4b: hourly token refresh check
                if int(time.time()) % 3600 < 10:
                    try:
                        await _v115_check_and_refresh_token()
                    except Exception as _e:
                        logger.debug("[v115-4b] periodic refresh err: %s", _e)
                # v116-3a: periodic live-state scan (every 30s)
                if int(time.time()) % 30 < 5:
                    try:
                        _agents_snap = {
                            aid: {
                                "port": getattr(inst, "port", None),
                                "workspace": getattr(inst, "workspace", None),
                            }
                            for aid, inst in (
                                orchestrator._agent_instances or {}
                            ).items()
                        }
                        await _scan_live_routes_v116(_agents_snap)
                    except Exception as _e3:
                        logger.debug("[v116-3a] scan err: %s", _e3)
                continue

            queue_name, raw_msg = result
            logger.info(
                "[PreviewConsumer] Received command from %s", queue_name,
            )

            try:
                msg = json.loads(raw_msg)
            except (json.JSONDecodeError, TypeError):
                logger.warning("[PreviewConsumer] Invalid JSON: %s", raw_msg[:200])
                continue

            cmd_type = msg.get("type", msg.get("tool_call", {}).get("name", ""))
            task_id = msg.get("task_id", "")
            callback_url = msg.get("callback_url", "")

            logger.info(
                "[PreviewConsumer] Processing: type=%s task_id=%s",
                cmd_type, task_id[:16],
            )

            if cmd_type == "preview_startup" or msg.get("is_preview"):
                # Preview build task — run ClaudeCode to install/build/start
                await _handle_preview_build(orchestrator, msg)
            elif cmd_type == "extend":
                # Extend keepalive — nothing to do in container, just ack
                logger.info("[PreviewConsumer] Extend acknowledged")
            elif cmd_type == "stop":
                logger.info("[PreviewConsumer] Stop command received")
                shutdown.set()
                break
            else:
                logger.info(
                    "[PreviewConsumer] Unknown command type: %s", cmd_type,
                )

            # Send callback if requested
            if callback_url and task_id:
                _send_command_callback(callback_url, task_id, success=True)

        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.error("[PreviewConsumer] Error: %s", exc)
            await asyncio.sleep(5)

    try:
        r.close()
    except Exception:
        pass
    logger.info("[PreviewConsumer] Consumer stopped")


async def _handle_preview_build(
    orchestrator: ContainerOrchestrator,
    msg: dict,
) -> None:
    """Handle preview build command by running ClaudeCode CLI.

    Args:
        orchestrator: The orchestrator instance.
        msg: The task message from Redis.
    """
    import subprocess

    prompt = msg.get("tool_call", {}).get("input", {}).get("prompt", "")
    worktree_dir = msg.get("worktree_dir", "/workspace/delivery")
    timeout = msg.get("timeout", 900)
    session_id = msg.get("session_id", "")
    callback_url = msg.get("callback_url", "")

    if not prompt:
        logger.warning("[PreviewBuild] No prompt in task, skipping")
        return

    logger.info(
        "[PreviewBuild] Starting build in %s (timeout=%ds)",
        worktree_dir, timeout,
    )

    try:
        # Run ClaudeCode CLI for preview setup
        cmd = [
            "claude", "--print", "--verbose",
            "--output-format", "stream-json",
            "-p", prompt,
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=worktree_dir,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=timeout,
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            logger.error("[PreviewBuild] Timed out after %ds", timeout)
            if callback_url and session_id:
                _send_command_callback(
                    callback_url, session_id,
                    success=False, error="Build timed out",
                )
            return

        rc = proc.returncode
        logger.info("[PreviewBuild] ClaudeCode exited with rc=%d", rc)

        if callback_url and session_id:
            _send_command_callback(
                callback_url, session_id,
                success=(rc == 0),
                error=stderr.decode()[-500:] if rc != 0 else "",
            )

    except Exception as exc:
        logger.error("[PreviewBuild] Failed: %s", exc)
        if callback_url and session_id:
            _send_command_callback(
                callback_url, session_id,
                success=False, error=str(exc),
            )


def _send_command_callback(
    url: str,
    task_id: str,
    success: bool = True,
    error: str = "",
) -> None:
    """Send callback to backend after processing a command."""
    import urllib.request
    import urllib.error

    payload = json.dumps({
        "task_id": task_id,
        "success": success,
        "error": error,
    }).encode("utf-8")

    headers = {
        "Content-Type": "application/json",
    }

    try:
        req = urllib.request.Request(url, data=payload, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as resp:
            logger.info(
                "[PreviewCallback] %s → %d", url, resp.status,
            )
    except Exception as exc:
        logger.warning("[PreviewCallback] Failed: %s", exc)


async def _start_preview_proxy(
    services: list[dict],
) -> asyncio.Task | None:
    """Start Caddy reverse proxy for preview.

    Generates a Caddyfile that routes API requests to the backend
    service and everything else to the frontend service.  Falls back
    to a simple TCP proxy if Caddy is not available.

    Args:
        services: List of service dicts from startup manifest.

    Returns:
        The asyncio task running the proxy, or None on failure.
    """
    if not services:
        logger.warning("[PreviewProxy] No services to proxy")
        return None

    listen_port = 8080

    # Classify services into frontend and backend by name/port
    _backend_hints = ("backend", "api", "server", "express", "django",
                      "fastapi", "flask")
    frontend_port = None
    backend_port = None
    for svc in services:
        name = (svc.get("name") or "").lower()
        port = svc.get("port", 0)
        if any(h in name for h in _backend_hints) or port == 8000:
            backend_port = port
        elif frontend_port is None:
            frontend_port = port
    if frontend_port is None:
        frontend_port = services[0].get("port", 3000)

    # Build Caddyfile
    caddyfile = f":{listen_port} {{\n"
    if backend_port and backend_port != frontend_port:
        caddyfile += (
            f"    handle /api/* {{\n"
            f"        reverse_proxy localhost:{backend_port}\n"
            f"    }}\n"
        )
        logger.info(
            "[PreviewProxy] /api/* → localhost:%d", backend_port,
        )
    caddyfile += (
        f"    handle {{\n"
        f"        reverse_proxy localhost:{frontend_port}\n"
        f"    }}\n"
        f"}}\n"
    )

    # Check if Caddy is available; try to install from OSS if missing
    import shutil
    if not shutil.which("caddy"):
        logger.info("[PreviewProxy] Caddy not found, downloading from OSS...")
        try:
            import oss2 as _oss2
            _ak = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_ID", "")
            _sk = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_SECRET", "")
            if _ak and _sk:
                _auth = _oss2.Auth(_ak, _sk)
                _ep = os.environ.get(
                    "OSS_ENDPOINT",
                    "oss-cn-hangzhou-internal.aliyuncs.com",
                )
                _bkt = _oss2.Bucket(
                    _auth, _ep,
                    os.environ.get("OSS_BUCKET", "pro-hive"),
                )
                _caddy_path = "/tmp/caddy"
                _bkt.get_object_to_file(
                    "tools/caddy-linux-amd64",
                    _caddy_path,
                )
                os.chmod(_caddy_path, 0o755)
                # Add to PATH so shutil.which finds it
                os.environ["PATH"] = (
                    "/tmp:" + os.environ.get("PATH", "")
                )
                logger.info("[PreviewProxy] Caddy installed from OSS")
        except Exception as exc:
            logger.warning(
                "[PreviewProxy] Caddy download failed: %s", exc,
            )

    if not shutil.which("caddy"):
        logger.warning(
            "[PreviewProxy] Caddy not available, falling back to "
            "TCP proxy (single service only)"
        )
        # Fallback: simple TCP proxy to frontend only
        return await _start_tcp_proxy(listen_port, frontend_port)

    # Write Caddyfile and start Caddy
    caddyfile_path = "/tmp/Caddyfile"
    with open(caddyfile_path, "w") as f:
        f.write(caddyfile)
    logger.info("[PreviewProxy] Caddyfile:\n%s", caddyfile)

    async def _run_caddy():
        try:
            proc = await asyncio.create_subprocess_exec(
                "caddy", "run", "--config", caddyfile_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            logger.info(
                "[PreviewProxy] Caddy started on :%d → "
                "frontend:%d, backend:%s",
                listen_port, frontend_port,
                backend_port or "none",
            )
            await proc.wait()
        except asyncio.CancelledError:
            proc.terminate()
            logger.info("[PreviewProxy] Caddy stopped")

    task = asyncio.create_task(_run_caddy())
    await asyncio.sleep(1.0)
    if task.done():
        logger.error("[PreviewProxy] Caddy exited immediately")
        return None
    return task


async def _start_tcp_proxy(
    listen_port: int,
    upstream_port: int,
) -> asyncio.Task | None:
    """Simple TCP proxy fallback when Caddy is unavailable."""

    async def _pipe(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ):
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                writer.write(data)
                await writer.drain()
        except (ConnectionResetError, BrokenPipeError, OSError):
            pass
        finally:
            writer.close()

    async def _handle(
        cr: asyncio.StreamReader, cw: asyncio.StreamWriter,
    ):
        try:
            ur, uw = await asyncio.open_connection(
                "127.0.0.1", upstream_port,
            )
        except OSError:
            cw.close()
            return
        await asyncio.gather(_pipe(cr, uw), _pipe(ur, cw))

    async def _run():
        try:
            server = await asyncio.start_server(
                _handle, "0.0.0.0", listen_port,
            )
            logger.info(
                "[PreviewProxy] TCP fallback: 0.0.0.0:%d → "
                "localhost:%d",
                listen_port, upstream_port,
            )
            async with server:
                await server.serve_forever()
        except OSError as exc:
            logger.error(
                "[PreviewProxy] Failed to bind :%d: %s",
                listen_port, exc,
            )
        except asyncio.CancelledError:
            logger.info("[PreviewProxy] TCP proxy stopped")

    task = asyncio.create_task(_run())
    await asyncio.sleep(0.5)
    if task.done():
        return None
    return task


async def _service_health_watchdog(
    services: list[dict],
    shutdown: asyncio.Event,
) -> None:
    """Periodically check service health, restart dead services.

    Runs every 30s during preview keepalive.  If a service is dead,
    restarts it from the agent workspace (where deps are installed).
    """
    import time as _time

    check_interval = 30
    last_restart: dict[str, float] = {}

    while not shutdown.is_set():
        try:
            await asyncio.sleep(check_interval)
        except asyncio.CancelledError:
            break

        for svc in services:
            name = svc.get("name", "service")
            port = svc.get("port", 0)
            health = svc.get("health", "/")
            start_cmd = svc.get("start", "")
            url = f"http://localhost:{port}{health}"

            # Quick health check
            alive = False
            try:
                proc = await asyncio.create_subprocess_exec(
                    "curl", "-sf", "--max-time", "2", url,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                await asyncio.wait_for(proc.communicate(), timeout=5)
                alive = proc.returncode == 0
            except Exception:
                pass

            if alive:
                continue

            # Backoff: don't restart more than once per 60s
            now = _time.time()
            if now - last_restart.get(name, 0) < 60:
                continue
            last_restart[name] = now

            if not start_cmd:
                continue

            source_dir = svc.get("_source_dir", "/workspace/delivery")
            cwd_rel = svc.get("cwd", ".")
            work_dir = os.path.join(source_dir, cwd_rel)
            if not os.path.isdir(work_dir):
                work_dir = source_dir

            logger.warning(
                "[ServiceWatchdog] %s down at %s, restarting in %s",
                name, url, work_dir,
            )
            try:
                await asyncio.create_subprocess_shell(
                    f"PORT={port} stdbuf -oL -eL nohup {start_cmd} "
                    f"> /tmp/svc-{name}-watchdog.log 2>&1 &",
                    cwd=work_dir,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                await asyncio.sleep(3)
                # Verify
                proc = await asyncio.create_subprocess_exec(
                    "curl", "-sf", "--max-time", "3", url,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                await asyncio.wait_for(proc.communicate(), timeout=8)
                if proc.returncode == 0:
                    logger.info(
                        "[ServiceWatchdog] %s restarted OK", name,
                    )
                else:
                    logger.warning(
                        "[ServiceWatchdog] %s restart failed", name,
                    )
            except Exception as exc:
                logger.error(
                    "[ServiceWatchdog] %s restart error: %s", name, exc,
                )

    logger.info("[ServiceWatchdog] Stopped")


async def _preview_keepalive_if_needed(
    orchestrator: ContainerOrchestrator,
) -> None:
    """Start preview keepalive if a non-static service is running.

    Reads the startup manifest from self-test, notifies the backend,
    then enters a sleep loop until SIGTERM is received (container stop).

    Args:
        orchestrator: The orchestrator instance.
    """
    manifest = _read_startup_manifest()
    if not manifest:
        logger.info("[PreviewKeepAlive] No startup manifest, skipping")
        return

    project_type = manifest.get("project_type", "")
    if project_type in ("static", "none", ""):
        logger.info(
            "[PreviewKeepAlive] Project type '%s', no keepalive needed",
            project_type,
        )
        return

    # ── Start TCP proxy: 0.0.0.0:80 → localhost:{port} ──
    services = manifest.get("services", [])
    proxy_task = await _start_preview_proxy(services)

    # Public port is 80 (open in security group); fallback to service port
    preview_port = 8080 if proxy_task else (
        services[0].get("port", 3000) if services else 3000
    )
    manifest["service_url"] = f"http://localhost:{preview_port}"
    manifest["preview_port"] = preview_port

    logger.info(
        "[PreviewKeepAlive] Service running at :%d (type=%s), "
        "notifying backend and entering keepalive...",
        preview_port,
        project_type,
    )

    # Mark in result that preview is active (Celery reads this from OSS)
    result_path = "/workspace/result.json"
    try:
        with open(result_path, "r", encoding="utf-8") as f:
            result_data = json.load(f)
        result_data["preview_ready"] = True
        result_data["preview_manifest"] = manifest
        with open(result_path, "w", encoding="utf-8") as f:
            json.dump(result_data, f, indent=2, default=str)
        # Re-upload to OSS so Celery can detect keepalive
        orchestrator._upload_final_result(result_data)
    except Exception as exc:
        logger.warning("[PreviewKeepAlive] Failed to update result: %s", exc)

    # Notify backend to create PreviewSession
    await _notify_preview_ready(orchestrator, manifest)

    # SSE event for frontend
    orchestrator.sse.on_progress(
        phase="preview_keepalive",
        message=f"Preview service running at {manifest.get('service_url', '?')}",
    )

    # Enter keepalive loop — consume Redis commands until SIGTERM
    shutdown = asyncio.Event()

    def _handle_sigterm(*_args):
        logger.info("[PreviewKeepAlive] SIGTERM received, shutting down")
        shutdown.set()

    import signal
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, _handle_sigterm)
    loop.add_signal_handler(signal.SIGINT, _handle_sigterm)

    # Start Redis command consumer alongside keepalive
    consumer_task = asyncio.create_task(
        _preview_command_consumer(orchestrator, shutdown)
    )

    # Start service health watchdog — restarts dead services
    watchdog_task = asyncio.create_task(
        _service_health_watchdog(services, shutdown)
    )

    logger.info("[PreviewKeepAlive] Keepalive active, consuming commands...")
    await shutdown.wait()

    watchdog_task.cancel()
    consumer_task.cancel()
    try:
        await consumer_task
    except asyncio.CancelledError:
        pass
    try:
        await watchdog_task
    except asyncio.CancelledError:
        pass

    # Clean up proxy
    if proxy_task and not proxy_task.done():
        proxy_task.cancel()
        try:
            await proxy_task
        except asyncio.CancelledError:
            pass
        logger.info("[PreviewKeepAlive] Preview proxy stopped")

    logger.info("[PreviewKeepAlive] Exiting keepalive")


async def _fire_eval_and_preview_for_created_skills(
    *,
    api_client,
    create_result: dict,
    round_id: str,
    reason: str,
) -> None:
    """For each newly-created skill, fire-and-forget POST to
    /skills/{name}/eval-and-preview/ to enqueue the official
    skill-creator pipeline. Errors logged but never raised — eval+preview
    is post-hoc and the round must proceed regardless."""
    for created in create_result.get('created', []):
        name = created.get('name')
        if not name:
            continue
        try:
            await asyncio.to_thread(
                api_client.post,
                f'/api/v1/skills/{name}/eval-and-preview/',
                {
                    'reason': reason,
                    'round_id': round_id,
                },
            )
            logger.info(
                '[P-G.5] enqueued eval-and-preview for %s', name,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                '[P-G.5] eval-and-preview enqueue failed for %s: %s',
                name, exc,
            )


if __name__ == "__main__":
    exit_code = asyncio.run(main())
    sys.exit(exit_code)
