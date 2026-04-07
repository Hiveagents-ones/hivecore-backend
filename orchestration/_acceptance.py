# -*- coding: utf-8 -*-
"""Acceptance validation module for container orchestration.

Extracted from ContainerOrchestrator to keep acceptance logic
self-contained and independently testable.

Two-phase validation flow:
    Phase 1 (Preparation): Analyze project, install tools, start services.
    Phase 2 (Validation):  Multi-phase validation (technical, fulfillment, UX).

Scoring uses a separate LLM via OpenAI-compatible function calling,
with a regex-based fallback parser.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import stat
import subprocess
import time
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from .sse_bridge import SSEBridge
    from .workspace_manager import WorkspaceManager

logger = logging.getLogger(__name__)

# Return code for circuit-breaker kills (distinct from idle watchdog's -1)
_LOOP_RC = -2
_LOOP_WINDOW = 10      # sliding window size
_LOOP_THRESHOLD = 3    # same pattern N times = loop


# -----------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------

def _detect_loop(recent: list[dict]) -> tuple[bool, str]:
    """Detect repetitive patterns in a sliding window of tool calls.

    Returns:
        (is_loop, description) tuple.
    """
    if len(recent) < _LOOP_THRESHOLD:
        return False, ""

    descs = [t["desc"][:100] for t in recent]

    # Pattern 1: Same command repeated N times
    from collections import Counter
    counts = Counter(descs)
    for desc, count in counts.most_common(3):
        if count >= _LOOP_THRESHOLD:
            return True, f"repeated {count}x: {desc}"

    # Pattern 2: TaskOutput polling same task 3+ times
    polls = [t for t in recent if "TaskOutput" in t["name"]]
    if len(polls) >= _LOOP_THRESHOLD:
        targets = [t["desc"] for t in polls]
        if len(set(targets)) == 1:
            return True, f"polling same task {len(polls)}x: {targets[0]}"

    # Pattern 3: install → check → remove → install cycle
    cycle_kw = ("npm install", "rm -rf", "yarn install", "yarn add",
                "npm cache clean", "pnpm install")
    cycle_hits = sum(
        1 for d in descs
        if any(k in d.lower() for k in cycle_kw)
    )
    if cycle_hits >= 4:
        return True, "install/remove cycle detected"

    return False, ""


def _format_tool_desc(tool_name: str, tool_input: dict[str, Any]) -> str:
    """Build a short human-readable description for a tool call."""
    if tool_name in ("Bash", "bash"):
        cmd = tool_input.get("command", "")
        return cmd[:300] if cmd else "执行命令"
    if tool_name in ("Read", "read"):
        return tool_input.get("file_path", "读取文件")[:200]
    if tool_name in ("Edit", "Write"):
        return tool_input.get("file_path", "编辑文件")[:200]
    if tool_name in ("Grep", "grep"):
        pattern = tool_input.get("pattern", "")
        return f"搜索: {pattern[:100]}" if pattern else "搜索文件"
    for v in tool_input.values():
        s = str(v)[:200]
        if s:
            return s
    return tool_name


# -----------------------------------------------------------------------
# AcceptanceValidator
# -----------------------------------------------------------------------

class AcceptanceValidator:
    """Run two-phase acceptance validation inside the container.

    Args:
        config: Orchestrator config dict.
        workspace: WorkspaceManager instance.
        sse: ContainerSSEBridge for SSE events.
        task_board: ProjectTaskBoard for requirement context.
        requirement: Original user requirement text.
        shared_dir: Shared directory path for reference materials.
    """

    _ACCEPT_NODE = "accept-main"
    _ACCEPT_AGENT = "验收验证"

    def __init__(
        self,
        *,
        config: dict[str, Any],
        workspace: "WorkspaceManager",
        sse: "SSEBridge",
        task_board: Any,
        requirement: str,
        shared_dir: str = "",
        service_url: str | None = None,
        all_service_urls: list[dict] | None = None,
        agent_instances: dict[str, Any] | None = None,
        executor: Any | None = None,
    ) -> None:
        self.config = config
        self.workspace = workspace
        self.sse = sse
        self.task_board = task_board
        self.requirement = requirement
        self._shared_dir = shared_dir
        self._service_url = service_url
        self._all_service_urls = all_service_urls or []
        self._agent_instances = agent_instances or {}
        self._executor = executor
        self._readonly_active = False

    # ------------------------------------------------------------------
    # Workspace read-only protection
    # ------------------------------------------------------------------

    # Directories that must stay writable at runtime (e.g. JSON-file
    # databases, upload targets, log sinks).  Matching is by directory
    # *name* anywhere in the path — generic, not project-specific.
    _RUNTIME_WRITABLE_DIRS = frozenset({
        "data", "db", "logs", "tmp", "uploads",
        "storage", ".cache", "sessions",
    })

    def _make_workspace_readonly(self) -> None:
        """Remove write permission from workspace files (OS-level).

        This is the only reliable way to prevent the LLM from modifying
        code during acceptance — ``disallowed_tools`` and prompt rules
        can be bypassed via Bash (sed, echo >, etc.).

        Directories listed in ``_RUNTIME_WRITABLE_DIRS`` are preserved
        so that running services can write data files during testing.
        """
        repo_dir = self.workspace.repo_dir
        if not repo_dir or not os.path.isdir(repo_dir):
            return

        # Create a writable scratch area for acceptance tools
        scratch = os.path.join(repo_dir, ".acceptance_scratch")
        os.makedirs(scratch, exist_ok=True)

        _skip_dirs = {".git", ".acceptance_scratch", "node_modules"}

        for root, dirs, files in os.walk(repo_dir):
            rel = os.path.relpath(root, repo_dir)
            # Skip scratch and .git
            if rel == ".acceptance_scratch" or rel.startswith(
                ".acceptance_scratch" + os.sep
            ):
                continue
            if "/.git" in root or root.endswith("/.git") or rel == ".git" or rel.startswith(".git" + os.sep):
                continue
            # Skip runtime-writable directories (by any path component)
            parts = set(rel.replace(os.sep, "/").split("/"))
            if parts & self._RUNTIME_WRITABLE_DIRS:
                continue

            for fname in files:
                fpath = os.path.join(root, fname)
                try:
                    st = os.stat(fpath)
                    os.chmod(fpath, st.st_mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)
                except OSError:
                    pass

            for dname in dirs:
                if dname in _skip_dirs or dname in self._RUNTIME_WRITABLE_DIRS:
                    continue
                dpath = os.path.join(root, dname)
                try:
                    st = os.stat(dpath)
                    os.chmod(dpath, st.st_mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)
                except OSError:
                    pass

        self._readonly_active = True
        logger.info("Workspace set to read-only: %s", repo_dir)

    def _restore_workspace_writable(self) -> None:
        """Restore write permissions after acceptance completes."""
        if not self._readonly_active:
            return
        repo_dir = self.workspace.repo_dir
        if not repo_dir or not os.path.isdir(repo_dir):
            return

        for root, dirs, files in os.walk(repo_dir):
            rel = os.path.relpath(root, repo_dir)
            if rel == ".acceptance_scratch" or rel.startswith(
                ".acceptance_scratch" + os.sep
            ):
                continue
            if "/.git" in root or root.endswith("/.git") or rel == ".git" or rel.startswith(".git" + os.sep):
                continue

            for dname in dirs:
                if dname in (".git", ".acceptance_scratch", "node_modules"):
                    continue
                dpath = os.path.join(root, dname)
                try:
                    os.chmod(dpath, os.stat(dpath).st_mode | stat.S_IWUSR)
                except OSError:
                    pass

            for fname in files:
                fpath = os.path.join(root, fname)
                try:
                    os.chmod(fpath, os.stat(fpath).st_mode | stat.S_IWUSR)
                except OSError:
                    pass

        # Clean up scratch dir
        scratch = os.path.join(repo_dir, ".acceptance_scratch")
        if os.path.isdir(scratch):
            import shutil
            shutil.rmtree(scratch, ignore_errors=True)

        self._readonly_active = False
        logger.info("Workspace write permissions restored: %s", repo_dir)

    # ------------------------------------------------------------------
    # Service pre-check
    # ------------------------------------------------------------------

    async def _verify_service_alive(self) -> str | None:
        """Pre-check that ``_service_url`` is actually reachable.

        Tries multiple paths (/, /health, /api/health) because the
        root path may return 404 while health endpoints respond fine.

        Returns:
            Curl output proving the service responds, or None if
            unreachable / no service URL configured.
        """
        if not self._service_url:
            return None

        base = self._service_url.rstrip("/")
        paths_to_try = ["", "/health", "/api/health", "/api"]

        for path in paths_to_try:
            url = f"{base}{path}" if path else base
            try:
                proc = await asyncio.create_subprocess_exec(
                    "curl", "-s", "--max-time", "5", "-o", "/dev/null",
                    "-w", "%{http_code}", url,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout, _ = await asyncio.wait_for(
                    proc.communicate(), timeout=10,
                )
                status_code = stdout.decode().strip()
                if status_code and status_code[0] in ("2", "3"):
                    # Got a successful response — fetch body from root
                    proc2 = await asyncio.create_subprocess_exec(
                        "curl", "-s", "--max-time", "5", base,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    body_out, _ = await asyncio.wait_for(
                        proc2.communicate(), timeout=10,
                    )
                    body = body_out.decode("utf-8", errors="replace")[:500]
                    logger.info(
                        "Service alive at %s (verified via %s, status=%s)",
                        base, url, status_code,
                    )
                    return body or f"Service responded with {status_code}"
            except Exception:
                continue

        logger.warning("Service at %s not reachable on any path", base)
        return None

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    async def run(self, llm_config: dict) -> dict[str, Any]:
        """Run two-phase acceptance: preparation then validation.

        CLI phases use the sandbox model.  Scoring uses the
        acceptance-specific model via OpenAI-compatible function calling.

        Args:
            llm_config: LLM configuration dict.

        Returns:
            Dict with keys: status, score, checks, recommendations,
            per_requirement, report_s3_key.
        """
        skip = self.config.get("skip_acceptance", False)
        if skip:
            return {"status": "skipped", "score": 1.0, "recommendations": []}

        if hasattr(self.workspace, "list_files"):
            files = self.workspace.list_files(self.workspace.repo_dir)
        else:
            files = self.workspace.list_merged_files()
        if not files:
            return {
                "status": "failed",
                "score": 0,
                "recommendations": [
                    "Delivery directory is empty — agent code was not "
                    "pushed to the shared repository.",
                ],
                "reason": "No files to validate",
            }

        file_list = "\n".join(f"- {f['path']}" for f in files[:50])

        # Build per-requirement acceptance criteria
        req_sections: list[str] = []
        req_ids: list[str] = []
        for tid, task_item in self.task_board.global_tasks.items():
            if tid.startswith("_") or tid == "scaffold":
                continue
            req_ids.append(tid)
            req_sections.append(
                f"### Requirement [{tid}]\n{task_item.description}"
            )

        requirements_block = "\n\n".join(req_sections) if req_sections else (
            f"### Single Requirement\n{self.requirement}"
        )

        # Project metadata for context-aware validation
        artifact_type = self.config.get("artifact_type", "")
        deliverables = self.config.get("deliverables", [])
        artifact_desc = self._build_artifact_desc(artifact_type, deliverables)

        # Disable extended thinking for third-party API providers
        cli_config = dict(llm_config)
        cli_config["disable_thinking"] = True

        # ── Pre-check: verify running service is reachable ────
        service_proof: str | None = None
        if self._service_url:
            service_proof = await self._verify_service_alive()
            if not service_proof:
                logger.warning(
                    "Service URL %s is not reachable, clearing",
                    self._service_url,
                )
                # Don't tell the LLM about a dead service URL
                self._service_url = None

        # ── Phase 1: Acceptance Preparation ─────────────────────
        # Prep is ALWAYS lightweight: install validation tools only.
        # Service startup is handled by the orchestrator's
        # _start_services() before acceptance runs.
        # Prep must NEVER modify code or start services.
        svc_msg = (
            f" (service at {self._service_url})"
            if self._service_url else ""
        )
        logger.info("Running lightweight prep%s", svc_msg)
        prep_result = await self._run_prep_phase(
            cli_config, file_list, artifact_desc,
            max_turns=10,
        )
        if self._service_url:
            prep_summary = (
                f"PREP_COMPLETE (service at {self._service_url})\n"
                f"- Service verified: {(service_proof or '')[:200]}\n"
                f"- {prep_result.get('summary', '')}\n"
            )
        elif not prep_result["success"]:
            self.sse.on_agent_status(
                self._ACCEPT_NODE, self._ACCEPT_AGENT, "failed",
                message="验收准备失败",
            )
            return {
                "status": "env_failed",
                "score": 0,
                "prep_error": prep_result["error"],
                "recommendations": [
                    "Acceptance prep failed. "
                    "Agents should fix build/startup issues."
                ],
            }
        else:
            prep_summary = prep_result["summary"]

        # ── Deterministic Playwright screenshots ──────────────
        # Capture page screenshots + console errors + HTML before
        # handing to LLM.  This ensures ux evidence exists even if
        # the LLM fails to use Playwright MCP tools.
        browser_evidence = await self._capture_browser_evidence()

        # ── Make workspace read-only (OS-level enforcement) ───
        # disallowed_tools is unreliable — LLM can bypass via Bash.
        # chmod is the only hard guarantee that code won't be modified.
        self._make_workspace_readonly()

        # ── Phase 2: Acceptance Validation ──────────────────────
        try:
            full_text = await self._run_validation_phase(
                cli_config, file_list, artifact_desc,
                requirements_block, prep_summary,
                browser_evidence=browser_evidence,
            )
        except asyncio.TimeoutError:
            logger.warning("Acceptance validation timed out")
            self.sse.on_agent_status(
                self._ACCEPT_NODE, self._ACCEPT_AGENT, "failed",
                message="验收超时",
            )
            return {
                "status": "error",
                "score": 0,
                "recommendations": ["Acceptance validation timed out"],
            }
        except Exception as exc:
            logger.exception("Acceptance validation failed")
            self.sse.on_agent_status(
                self._ACCEPT_NODE, self._ACCEPT_AGENT, "failed",
                message=f"验收异常: {str(exc)[:200]}",
            )
            return {
                "status": "error",
                "score": 0,
                "recommendations": [str(exc)],
            }
        finally:
            # ALWAYS restore write permissions — even on error/timeout.
            # Subsequent fix rounds need to modify code.
            self._restore_workspace_writable()

        # Dump MCP hook log if any (helps diagnose Playwright issues)
        _hook_log = "/tmp/mcp-hook.log"
        if os.path.isfile(_hook_log):
            try:
                with open(_hook_log) as f:
                    for line in f.read().strip().splitlines()[-20:]:
                        logger.info(line)
                os.unlink(_hook_log)
            except Exception:
                pass

        if not full_text.strip():
            logger.warning("Acceptance: validation returned empty text")

        # ── Scoring ─────────────────────────────────────────────
        acceptance = await self._score_via_tool_call(
            full_text, requirements_block, req_ids, llm_config,
        )

        if acceptance.get("status") == "error":
            logger.warning(
                "Acceptance scoring failed. full_text (%d chars): %s",
                len(full_text),
                full_text[:1000],
            )

        # Post-process per_requirement results
        self._post_process_per_requirement(acceptance)

        # ── Deterministic score: override LLM's subjective number ──
        self._recalculate_score(acceptance)

        # ── Acceptance Roundtable: git blame + ask_peer ──────────
        # When agents are still alive, ask responsible agents about
        # failures via A2A before returning the final result.
        if (
            self._agent_instances
            and self._executor
            and acceptance.get("score", 0) < 0.9
        ):
            roundtable_issues = await self._acceptance_roundtable(
                acceptance, full_text,
            )
            if roundtable_issues:
                acceptance["roundtable_issues"] = roundtable_issues

        # Emit final acceptance status via SSE
        score = acceptance.get("score", 0)
        status = acceptance.get("status", "error")
        if status in ("passed", "partial"):
            self.sse.on_agent_status(
                self._ACCEPT_NODE, self._ACCEPT_AGENT, "completed",
                message=f"验收完成: {status} ({int(score * 100)}%)",
            )
        else:
            self.sse.on_agent_status(
                self._ACCEPT_NODE, self._ACCEPT_AGENT, "failed",
                message=f"验收失败: {status} ({int(score * 100)}%)",
            )

        logger.info(
            "Acceptance result: score=%s, status=%s, per_req=%d",
            acceptance.get("score"),
            acceptance.get("status"),
            len(acceptance.get("per_requirement", {})),
        )

        # Generate and upload Markdown acceptance report
        report_s3_key = self._upload_report(
            full_text, acceptance, requirements_block,
        )
        if report_s3_key:
            acceptance["report_s3_key"] = report_s3_key

        # Aggregate usage from prep + validation phases
        total_usage: dict[str, int | float] = {}
        for u in [prep_result.get("usage", {}), getattr(self, "_validation_usage", {})]:
            for k, v in (u or {}).items():
                if isinstance(v, (int, float)):
                    total_usage[k] = total_usage.get(k, 0) + v
        if total_usage:
            acceptance["usage"] = total_usage

        return acceptance

    # ------------------------------------------------------------------
    # Acceptance Roundtable: git blame + ask_peer
    # ------------------------------------------------------------------

    async def _acceptance_roundtable(
        self,
        acceptance: dict[str, Any],
        validation_text: str,
    ) -> list[dict[str, Any]]:
        """Ask responsible agents about issues found during validation.

        For each failed requirement, uses ``git blame`` to identify the
        agent that authored the relevant code, then sends an A2A peer
        query asking the agent to explain and fix the issue.

        Args:
            acceptance: Acceptance result dict with ``per_requirement``.
            validation_text: Raw validation output text.

        Returns:
            List of issue dicts with agent responses.
        """
        per_req = acceptance.get("per_requirement", {})
        issues: list[dict[str, Any]] = []

        for rid, rdata in per_req.items():
            if not isinstance(rdata, dict):
                continue
            if rdata.get("passed"):
                continue

            reason = rdata.get("reason", "未通过验收")
            file_hint = rdata.get("file", "")
            line_hint = rdata.get("line", 0)

            issue: dict[str, Any] = {
                "requirement_id": rid,
                "reason": reason,
                "file": file_hint,
                "agent_id": None,
                "agent_response": None,
            }

            # Attempt git blame to find the responsible agent
            agent_id = None
            if file_hint and os.path.isfile(
                os.path.join(self.workspace.repo_dir, file_hint)
            ):
                blame_line = max(1, int(line_hint or 1))
                try:
                    blame_out = subprocess.run(
                        [
                            "git", "blame", "-e",
                            "-L", f"{blame_line},{blame_line + 5}",
                            "--", file_hint,
                        ],
                        cwd=self.workspace.repo_dir,
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    if blame_out.returncode == 0:
                        agent_id = self._extract_agent_from_blame(
                            blame_out.stdout,
                        )
                except Exception:
                    logger.debug(
                        "git blame failed for %s:%s", file_hint, blame_line,
                        exc_info=True,
                    )

            # Fallback: look up the agent assigned to this requirement
            if not agent_id:
                agent_id = self._find_agent_for_requirement(rid)

            issue["agent_id"] = agent_id

            # Send A2A peer query to the responsible agent
            if agent_id and agent_id in self._agent_instances:
                inst = self._agent_instances[agent_id]
                question = (
                    f"验收发现问题（需求 [{rid}]）：{reason}\n"
                )
                if file_hint:
                    question += f"相关文件：{file_hint}"
                    if line_hint:
                        question += f":{line_hint}"
                    question += "\n"
                question += (
                    "请分析问题原因并修复。修复后 git push。"
                )
                try:
                    response = await self._ask_agent(inst, question)
                    issue["agent_response"] = response
                    logger.info(
                        "Roundtable: agent %s responded to [%s] (%d chars)",
                        agent_id, rid, len(response or ""),
                    )
                except Exception:
                    logger.warning(
                        "Roundtable: failed to query agent %s for [%s]",
                        agent_id, rid, exc_info=True,
                    )

            issues.append(issue)
            if len(issues) >= 5:
                break

        return issues

    @staticmethod
    def _extract_agent_from_blame(blame_text: str) -> str | None:
        """Extract agent_id from git blame output.

        Agent commits use ``user.email = "{agent_id}@hivecore"``.

        Args:
            blame_text: Raw ``git blame -e`` output.

        Returns:
            Agent ID string, or None if not found.
        """
        # Pattern: <agent-id@hivecore>
        match = re.search(r"<([^@]+)@hivecore>", blame_text)
        return match.group(1) if match else None

    def _find_agent_for_requirement(self, req_id: str) -> str | None:
        """Look up the agent assigned to a requirement via task_board.

        Args:
            req_id: Requirement / node ID.

        Returns:
            Agent ID, or None.
        """
        for agent_id, board in self.task_board.agent_boards.items():
            if hasattr(board, "tasks") and req_id in board.tasks:
                return agent_id
        return None

    async def _ask_agent(
        self, inst: Any, question: str,
    ) -> str | None:
        """Send a peer query to an agent via A2A and return the answer.

        Args:
            inst: Agent instance with ``.url`` and ``.agent_id`` attrs.
            question: Question text to send.

        Returns:
            Agent's text response, or None on failure.
        """
        try:
            result = await self._executor.execute_node(
                node_id=f"roundtable-{inst.agent_id}",
                agent_url=inst.url,
                agent_role=getattr(inst, "role", "agent"),
                context=question,
                metadata={"type": "peer_query", "from_agent": "acceptance"},
            )
            return result.get("output_text", "")
        except Exception:
            logger.warning(
                "ask_agent failed for %s", inst.agent_id, exc_info=True,
            )
            return None

    # ------------------------------------------------------------------
    # Phase 1: Preparation
    # ------------------------------------------------------------------

    async def _run_prep_phase(
        self,
        cli_config: dict,
        file_list: str,
        artifact_desc: str,
        max_turns: int = 200,
    ) -> dict[str, Any]:
        """Analyze project and set up validation environment.

        Returns:
            Dict with keys: success (bool), summary (str),
            error (str, only when not success).
        """
        self.sse.on_agent_status(
            self._ACCEPT_NODE, self._ACCEPT_AGENT, "working",
            message="验收准备：分析项目并搭建验证环境...",
        )

        # ── Deterministic pre-steps ────────────────────────────────
        await self._auto_install_deps()
        playwright_status = await self._check_playwright()

        # ── LLM-driven prep ───────────────────────────────────────
        # Prep installs validation tools ONLY. Service startup is
        # handled by the orchestrator before this phase.
        prep_prompt = (
            "You are a QA environment engineer. Your ONLY job is to "
            "install validation tools needed for acceptance testing. "
            "Do NOT start services, modify code, or rebuild the project.\n\n"
            f"## Original Requirement\n\n{self.requirement}\n\n"
        )
        if artifact_desc:
            prep_prompt += f"## Project Type\n\n{artifact_desc}\n\n"
        prep_prompt += (
            f"## Files in Project\n\n{file_list}\n\n"
        )
        if self._service_url:
            prep_prompt += (
                f"## Running Service\n\n"
                f"The service is ALREADY running at **{self._service_url}**. "
                f"Do NOT kill, restart, or modify it.\n"
                f"Verify with: `curl -sf {self._service_url}`\n\n"
            )
        prep_prompt += (
            "## Your Task\n\n"
            "### Step 1: Identify project type\n"
            "Read key files (package.json, requirements.txt, etc.) "
            "to understand the tech stack.\n\n"
            "### Step 2: Install validation tools\n"
            + playwright_status
            + "\nIf you need additional testing packages, use China mirrors:\n"
            "```bash\n"
            "npm config set registry https://registry.npmmirror.com\n"
            "export PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple\n"
            "```\n\n"
            "**Rules**:\n"
            "- Project dependencies are already installed.\n"
            "- Only install VALIDATION tools (test runners, assertion libs).\n"
            "- Do NOT modify any project files.\n"
            "- Do NOT start or restart services.\n"
            "- Do NOT use cat > / echo > / mv to write files.\n"
            "- pip must include `--break-system-packages`\n\n"
            "### Step 3: Verify readiness\n"
        )
        if self._service_url:
            prep_prompt += (
                f"Run `curl -sf {self._service_url}` to confirm "
                "the service is reachable.\n\n"
            )
        else:
            prep_prompt += (
                "Check if any service is already running on common ports "
                "(3000, 5173, 8080).\n\n"
            )
        prep_prompt += (
            "## Output\n\n"
            "```\n"
            "PREP_COMPLETE\n"
            "- Project type: <type>\n"
            "- Validation tools: <installed list>\n"
            "- Service reachable: <yes/no>\n"
            "```\n\n"
            "If validation tools cannot be installed:\n"
            "```\n"
            "PREP_FAILED\n"
            "- Error: <what failed>\n"
            "```\n"
        )

        try:
            from claude_runner import ClaudeRunner
            runner = ClaudeRunner(sse=self.sse)
            result = await runner.run(
                prep_prompt,
                cwd=self.workspace.repo_dir,
                model=cli_config.get("model", ""),
                max_turns=max_turns, idle_timeout=300,
                api_key=cli_config.get("anthropic_api_key", ""),
                base_url=cli_config.get("anthropic_base_url", ""),
                phase="acceptance-prep",
                disable_thinking=cli_config.get("disable_thinking", False),
            )
            prep_text = result.text
            prep_rc = result.return_code

            # ── Circuit breaker retry: loop → restart with context ──
            if result.loop_detected:
                logger.warning(
                    "Prep loop detected (%s), retrying with corrective context",
                    result.loop_reason,
                )
                retry_prompt = (
                    prep_prompt
                    + "\n\n⚠️ PREVIOUS ATTEMPT FAILED — you were stuck "
                    "in a loop. Context:\n"
                    + (prep_text or "")[-300:]
                    + "\n\nYou MUST use a COMPLETELY DIFFERENT approach. "
                    "If an installation hung, skip it and use what's "
                    "already available (curl, node built-ins, etc.).\n"
                )
                result = await runner.run(
                    retry_prompt,
                    cwd=self.workspace.repo_dir,
                    model=cli_config.get("model", ""),
                    max_turns=0, idle_timeout=300,
                    api_key=cli_config.get("anthropic_api_key", ""),
                    base_url=cli_config.get("anthropic_base_url", ""),
                    phase="acceptance-prep-retry",
                    disable_thinking=cli_config.get("disable_thinking", False),
                )
                prep_text = result.text
                prep_rc = result.return_code
        except Exception as exc:
            logger.warning("Acceptance prep failed: %s", exc)
            return {
                "success": False,
                "summary": "",
                "error": f"Prep phase exception: {exc}",
            }

        # ── Parse result ──────────────────────────────────────────
        if prep_text and "PREP_COMPLETE" in prep_text:
            idx = prep_text.index("PREP_COMPLETE")
            summary = prep_text[idx:idx + 500]
            logger.info("Acceptance prep OK: %s", summary[:200])
            return {"success": True, "summary": summary, "usage": result.usage}

        # Prep failed or didn't finish
        error = ""
        if prep_text and "PREP_FAILED" in prep_text:
            idx = prep_text.index("PREP_FAILED")
            error = prep_text[idx:idx + 500]
        elif prep_text:
            # LLM didn't output marker — use tail as error context
            error = prep_text[-500:]
        else:
            error = "Prep produced no output (timeout or crash)"

        logger.warning("Acceptance prep FAILED: %s", error[:200])
        return {"success": False, "summary": "", "error": error, "usage": result.usage if 'result' in dir() else {}}

    async def _auto_install_deps(self) -> None:
        """Detect project type and install dependencies automatically.

        Supports: npm/yarn/pnpm (Node.js), pip (Python), bundler (Ruby).
        Runs before the LLM prep phase to ensure a reliable baseline.
        """
        repo_dir = self.workspace.repo_dir
        steps: list[str] = [
            # Do NOT kill running services — the orchestrator
            # started them deterministically before acceptance.
        ]

        # Detect and install based on manifest files
        _MIRROR = "--registry https://registry.npmmirror.com"
        manifests = {
            "package-lock.json": f"npm ci --ignore-scripts {_MIRROR} 2>/dev/null || npm install --ignore-scripts {_MIRROR} 2>/dev/null || true",
            "yarn.lock": "yarn install --frozen-lockfile 2>/dev/null || true",
            "pnpm-lock.yaml": "pnpm install --frozen-lockfile 2>/dev/null || true",
            "package.json": f"npm install --ignore-scripts {_MIRROR} 2>/dev/null || true",
            "requirements.txt": "pip3 install --break-system-packages -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt 2>/dev/null || true",
            "Pipfile": "pip3 install --break-system-packages pipenv 2>/dev/null && pipenv install 2>/dev/null || true",
            "Gemfile": "bundle install 2>/dev/null || true",
        }
        for manifest, cmd in manifests.items():
            path = os.path.join(repo_dir, manifest)
            if os.path.exists(path):
                steps.append(cmd)
                break  # Use the most specific match

        script = " && ".join(steps)
        try:
            proc = await asyncio.create_subprocess_shell(
                script,
                cwd=repo_dir,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await proc.wait()
            logger.info("Auto-install deps done (rc=%s)", proc.returncode)
        except Exception as exc:
            logger.warning("Auto-install deps failed: %s", exc)

    async def _check_playwright(self) -> str:
        """Deterministic check: is Playwright + Chromium available?

        Runs ``npx playwright test --version`` and a quick browser launch
        test.  Returns a prompt snippet telling the LLM exactly what is
        available so it does NOT waste turns installing.
        """
        repo_dir = self.workspace.repo_dir

        # Ensure we find the globally-installed Playwright + browsers
        pw_env = {
            **os.environ,
            "PLAYWRIGHT_BROWSERS_PATH": "/opt/playwright-browsers",
            "NODE_PATH": "/usr/local/lib/node_modules",
        }

        # Pre-install @playwright/mcp globally so the MCP server
        # doesn't need to download it on every launch via npx.
        # After install, also sync chromium binary to match the
        # playwright version — prevents "Executable doesn't exist"
        # when hot-update installs a newer @playwright/mcp than
        # the Dockerfile's pre-installed chromium binary.
        try:
            _check = await asyncio.create_subprocess_exec(
                "npm", "list", "-g", "@playwright/mcp",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=pw_env,
            )
            await asyncio.wait_for(_check.communicate(), timeout=10)
            if _check.returncode != 0:
                logger.info("Installing @playwright/mcp globally...")
                _inst = await asyncio.create_subprocess_exec(
                    "npm", "install", "-g", "@playwright/mcp",
                    "--registry=https://registry.npmmirror.com",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=pw_env,
                )
                await asyncio.wait_for(_inst.communicate(), timeout=60)
                logger.info("@playwright/mcp installed (rc=%d)", _inst.returncode)

                # @playwright/mcp bundles its own playwright-core
                # which may expect a different chromium revision than
                # the one pre-installed in the Docker image.  Rather
                # than downloading a new chromium (often unavailable on
                # China mirrors for alpha versions), symlink the
                # existing chromium dirs to the expected revision.
                self._fix_chromium_symlinks(pw_env)
        except Exception as exc:
            logger.warning("@playwright/mcp pre-install failed: %s", exc)

        # 1. Check playwright CLI
        try:
            proc = await asyncio.create_subprocess_exec(
                "npx", "playwright", "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=repo_dir,
                env=pw_env,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
            pw_version = stdout.decode().strip()
        except Exception:
            pw_version = ""

        if not pw_version:
            logger.info("Playwright not available")
            return (
                "**Playwright is NOT available.** Use `curl` and `node` "
                "for validation. Do NOT try to install Playwright.\n"
            )

        # 2. Quick browser launch test
        test_script = (
            "const {chromium}=require('playwright');"
            "(async()=>{"
            "try{const b=await chromium.launch({headless:true});"
            "await b.close();console.log('OK')}"
            "catch(e){console.log('FAIL:'+e.message.split('\\n')[0])}"
            "})();"
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                "node", "-e", test_script,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=repo_dir,
                env=pw_env,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
            browser_ok = stdout.decode().strip().startswith("OK")
        except Exception:
            browser_ok = False

        if browser_ok:
            logger.info("Playwright %s + Chromium: OK", pw_version)
            return (
                f"**Playwright {pw_version} + Chromium are pre-installed "
                f"and verified working.** Do NOT install or reinstall them. "
                f"Use them directly:\n"
                f"```bash\n"
                f"# REQUIRED env vars for using pre-installed Playwright:\n"
                f"export PLAYWRIGHT_BROWSERS_PATH=/opt/playwright-browsers\n"
                f"export NODE_PATH=/usr/local/lib/node_modules\n"
                f"```\n"
                f"```javascript\n"
                f"const {{ chromium }} = require('playwright');\n"
                f"const browser = await chromium.launch({{ headless: true }});\n"
                f"```\n"
                f"**CRITICAL**: Do NOT run `npx playwright install`, "
                f"`npm install playwright`, or any install command for "
                f"Playwright. Do NOT call `mcp__playwright__browser_install` "
                f"— browsers are ALREADY installed and working.\n"
            )
        else:
            logger.warning(
                "Playwright %s found but Chromium launch failed", pw_version,
            )
            return (
                f"**Playwright {pw_version} is installed but Chromium "
                f"cannot launch** (missing system libraries). "
                f"Use `curl` and `node` for validation instead. "
                f"Do NOT try to install Chromium — it will fail.\n"
            )

    @staticmethod
    def _fix_chromium_symlinks(pw_env: dict[str, str]) -> None:
        """Symlink pre-installed chromium dirs to the revision expected
        by the MCP-bundled playwright-core.

        @playwright/mcp bundles its own playwright-core which may
        expect a different chromium revision (e.g. 1217) than the one
        baked into the Docker image (e.g. 1208).  Downloading the new
        revision often fails in China VPC (npmmirror doesn't mirror
        alpha-channel builds).  Instead, we create symlinks from the
        expected revision dirs to the existing ones — the chromium
        binary is ABI-compatible across minor revisions.
        """
        import glob
        import json

        browsers_dir = pw_env.get(
            "PLAYWRIGHT_BROWSERS_PATH", "/opt/playwright-browsers",
        )
        mcp_browsers_json = (
            "/usr/local/lib/node_modules/@playwright/mcp/"
            "node_modules/playwright-core/browsers.json"
        )
        if not os.path.exists(mcp_browsers_json):
            return

        try:
            with open(mcp_browsers_json) as f:
                data = json.load(f)
        except Exception:
            return

        # Find existing chromium dirs (e.g. chromium-1208)
        existing: dict[str, str] = {}
        for d in glob.glob(os.path.join(browsers_dir, "chromium*")):
            if os.path.isdir(d) and not os.path.islink(d):
                # e.g. "chromium_headless_shell" from "chromium_headless_shell-1208"
                base = os.path.basename(d)
                parts = base.rsplit("-", 1)
                if len(parts) == 2:
                    existing[parts[0]] = d

        for browser in data.get("browsers", []):
            name = browser.get("name", "").replace("-", "_")
            rev = browser.get("revision", "")
            if "chromium" not in name or not rev:
                continue
            expected = os.path.join(browsers_dir, f"{name}-{rev}")
            if os.path.exists(expected):
                continue
            # Find a real dir with the same prefix
            if name in existing:
                try:
                    os.symlink(existing[name], expected)
                    logger.info(
                        "Chromium symlink: %s → %s",
                        os.path.basename(expected),
                        os.path.basename(existing[name]),
                    )
                except OSError:
                    pass

    # ------------------------------------------------------------------
    # Deterministic browser evidence capture
    # ------------------------------------------------------------------

    async def _capture_browser_evidence(self) -> str:
        """Capture screenshots + page content using Playwright.

        Runs a deterministic Node.js script (no LLM involved) to:
        1. Open each service URL in headless Chromium
        2. Wait for page load + JS execution
        3. Take a screenshot
        4. Extract page title, text content, console errors

        Returns a markdown-formatted evidence string for the LLM.
        """
        if not self._service_url:
            return ""

        urls = [self._service_url]
        repo_dir = self.workspace.repo_dir
        evidence_dir = os.path.join(repo_dir, ".acceptance_evidence")
        os.makedirs(evidence_dir, exist_ok=True)

        script = f"""
const {{ chromium }} = require('playwright');
(async () => {{
    const results = [];
    const browser = await chromium.launch({{ headless: true }});
    const urls = {json.dumps(urls)};

    for (const url of urls) {{
        const page = await browser.newPage();
        const consoleMessages = [];
        page.on('console', msg => {{
            if (msg.type() === 'error') consoleMessages.push(msg.text());
        }});

        try {{
            await page.goto(url, {{ waitUntil: 'networkidle', timeout: 15000 }});
            // Wait extra for JS to render
            await page.waitForTimeout(3000);

            const title = await page.title();
            const bodyText = await page.evaluate(() =>
                document.body ? document.body.innerText.substring(0, 2000) : '(empty body)'
            );
            const screenshot = '{evidence_dir}/page_' + urls.indexOf(url) + '.png';
            await page.screenshot({{ path: screenshot, fullPage: true }});

            results.push({{
                url, title, bodyText,
                screenshot,
                consoleErrors: consoleMessages,
                status: 'ok'
            }});
        }} catch (e) {{
            results.push({{
                url, error: e.message, status: 'error',
                consoleErrors: consoleMessages
            }});
        }}
        await page.close();
    }}
    await browser.close();
    console.log(JSON.stringify(results, null, 2));
}})();
"""
        script_path = os.path.join(evidence_dir, "_capture.cjs")
        with open(script_path, "w") as f:
            f.write(script)

        env = {
            **os.environ,
            "PLAYWRIGHT_BROWSERS_PATH": "/opt/playwright-browsers",
            "NODE_PATH": "/usr/local/lib/node_modules",
        }

        try:
            proc = await asyncio.create_subprocess_exec(
                "node", script_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=repo_dir,
                env=env,
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=60,
            )

            if proc.returncode != 0:
                logger.warning(
                    "Browser evidence capture failed (rc=%d): %s",
                    proc.returncode,
                    stderr.decode("utf-8", errors="replace")[:300],
                )
                return ""

            results = json.loads(stdout.decode("utf-8"))
            logger.info(
                "Browser evidence captured: %d page(s)",
                len(results),
            )

            # Format as markdown for the LLM
            parts = []
            for r in results:
                parts.append(f"### Page: {r['url']}\n")
                if r["status"] == "ok":
                    parts.append(f"- **Title**: {r.get('title', '(none)')}\n")
                    parts.append(
                        f"- **Screenshot**: saved to `{r.get('screenshot')}`\n"
                    )
                    body = r.get("bodyText", "")[:1000]
                    parts.append(
                        f"- **Page content** (first 1000 chars):\n"
                        f"```\n{body}\n```\n"
                    )
                    errs = r.get("consoleErrors", [])
                    if errs:
                        parts.append(
                            f"- **Console errors** ({len(errs)}):\n"
                        )
                        for e in errs[:5]:
                            parts.append(f"  - `{e[:200]}`\n")
                    else:
                        parts.append("- **Console errors**: none ✅\n")
                else:
                    parts.append(
                        f"- **Error**: {r.get('error', 'unknown')}\n"
                    )

            return "".join(parts)

        except asyncio.TimeoutError:
            logger.warning("Browser evidence capture timed out (60s)")
            return ""
        except Exception as exc:
            logger.warning("Browser evidence capture error: %s", exc)
            return ""

    # ------------------------------------------------------------------
    # Phase 2: Validation
    # ------------------------------------------------------------------

    async def _run_validation_phase(
        self,
        cli_config: dict,
        file_list: str,
        artifact_desc: str,
        requirements_block: str,
        prep_summary: str,
        browser_evidence: str = "",
    ) -> str:
        """Run multi-phase validation via Claude Code CLI.

        Returns:
            Full text output from the validation run.

        Raises:
            asyncio.TimeoutError: If validation times out.
        """
        self.sse.on_agent_status(
            self._ACCEPT_NODE, self._ACCEPT_AGENT, "working",
            message="开始多阶段验收验证...",
        )

        val_prompt = (
            "You are a QA acceptance validator. Your job is to TEST "
            "and EVALUATE, not to fix or modify code.\n\n"
            "## ABSOLUTE RULES\n\n"
            "⚠️ The workspace is **READ-ONLY** (enforced at OS level). "
            "Any attempt to write files WILL fail with Permission Denied. "
            "Do not waste turns trying to modify code.\n\n"
            "- **NEVER modify any project files** — the filesystem is "
            "read-only, all writes will fail\n"
            "- **NEVER start or restart services** — if a service URL is "
            "provided below, use it directly; do NOT run your own server\n"
            "- **ONLY use**: Read, Grep, Glob, curl, and headless "
            "browser (Playwright) for testing\n"
            "- If a service is not running, report it as a failure — "
            "do NOT try to start it yourself\n"
            "- If code has bugs, report them — do NOT fix them\n\n"
            f"## Original Requirement\n\n{self.requirement}\n\n"
        )
        if artifact_desc:
            val_prompt += f"## Project Type\n\n{artifact_desc}\n\n"
        if self._all_service_urls or self._service_url:
            svc_lines = []
            if self._all_service_urls:
                for svc in self._all_service_urls:
                    svc_lines.append(
                        f"- **{svc['name']}**: {svc['url']}"
                    )
            elif self._service_url:
                svc_lines.append(f"- **service**: {self._service_url}")
            val_prompt += (
                f"## Running Services (VERIFIED — USE THESE)\n\n"
                f"The following services are **already running** and "
                f"verified healthy:\n"
                + "\n".join(svc_lines) + "\n\n"
                f"Test ALL of them. For API backends, use `curl`. "
                f"For web frontends, use Playwright "
                f"(`mcp__playwright__browser_navigate`) to open the "
                f"page, take screenshots, and verify the UI.\n\n"
                f"**Rules**:\n"
                f"- Do NOT start, restart, or rebuild any service\n"
                f"- Do NOT run `npm start`, `node`, or ANY server command\n"
                f"- Use the URLs above directly\n\n"
            )
        if prep_summary:
            val_prompt += (
                f"## Environment Setup (done by prep engineer)\n\n"
                f"{prep_summary}\n\n"
            )
        _evidence_section = ""
        if browser_evidence:
            _evidence_section = (
                "## Browser Evidence (pre-captured by orchestrator)\n\n"
                "The orchestrator has already captured browser screenshots "
                "and page content. Use this as UX validation evidence.\n\n"
                f"{browser_evidence}\n\n"
                "If the screenshots show a working page with correct "
                "content, the UX score should be > 0. Only give UX=0 if "
                "the page is completely blank or shows an error.\n\n"
            )

        # Inject team consensus contracts so acceptance validates
        # against the same API specs the agents were given.
        _raw_contracts = self._load_contracts_section(max_chars=4000)
        _contracts_section = ""
        if _raw_contracts:
            _contracts_section = (
                "## API Contracts (Team Consensus)\n\n"
                "The team agreed on these API contracts during "
                "planning. Validate that the implementation "
                "matches these specs — correct endpoints, "
                "request/response formats, and ports.\n\n"
                f"{_raw_contracts}\n\n"
            )

        val_prompt += (
            f"## Requirements to Validate\n\n{requirements_block}\n\n"
            + _contracts_section
            + _evidence_section
            + f"## Files in Project\n\n{file_list}\n\n"
            + self._build_reference_context()
            + "## Validation Phases\n\n"
            "### Phase 1: Technical Validation (critical)\n\n"
            "Check if services are running and responding:\n"
            "- `curl` the service URL to verify it responds\n"
            "- If the service is NOT running, report failure "
            "(do NOT start it yourself)\n"
            "- Check for runtime errors via headless browser console\n"
            "- Any runtime error means score < 40\n\n"
            "If technical validation fails critically, stop and report.\n\n"
            "### Phase 2: Per-Requirement Fulfillment\n\n"
            "For EACH requirement, verify its implementation. "
            "Check for missing features, incomplete logic, edge cases.\n\n"
            "**通用完整性检查**（不满足则对应需求扣分）：\n"
            "- 如果项目有后端 API，必须有对应的管理后台 UI 页面"
            "（不能只有 API 没有界面）\n"
            "- 如果需求提到管理系统/管理后台/dashboard，"
            "必须有可操作的 Web 界面，纯 API 不算实现\n"
            "- 前后端交互的功能必须端到端验证"
            "（前端调后端 API 能正常工作）\n\n"
            "### Phase 3: User Experience Validation (MANDATORY)\n\n"
            "This is the most important phase. You must validate the "
            "deliverable as a real end user would experience it.\n\n"
            "You have a **Playwright MCP** tool set. You MUST follow "
            "this EXACT sequence for UX validation — do NOT write your "
            "own Node.js/Playwright scripts:\n\n"
            "**Step 1** (MANDATORY): "
            "`mcp__playwright__browser_navigate` → open the service URL\n"
            "**Step 2** (MANDATORY): "
            "`mcp__playwright__browser_snapshot` → get page structure, "
            "verify content elements exist\n"
            "**Step 3** (MANDATORY): "
            "`mcp__playwright__browser_take_screenshot` → save visual "
            "evidence (this is REQUIRED for UX scoring)\n"
            "**Step 4**: "
            "`mcp__playwright__browser_console_messages` → check for "
            "JS errors (any error = score < 40)\n"
            "**Step 5**: "
            "`mcp__playwright__browser_click` / `browser_type` → "
            "test interactive features (buttons, forms, theme toggle)\n\n"
            "⚠️ If you skip Steps 1-3, UX score will be 0%. "
            "Screenshots are the ONLY accepted visual evidence.\n\n"
            "Also verify:\n"
            "- If an API server is running, make real HTTP requests and "
            "verify response correctness.\n"
            "- If it's a CLI tool, run it with various inputs.\n"
            "- If it's a document, check structure and content quality.\n\n"
            "**Critical UX rules**:\n"
            "- A page with JS console errors is NOT acceptable — "
            "score < 40, regardless of how it looks.\n"
            "- A page that looks correct but has non-functional "
            "interactive elements is NOT 95% — it is a failure.\n"
            "- Visual validation alone is not enough. You must also "
            "verify that the code actually runs without errors.\n\n"
            "## Output\n\n"
            "After running all checks, write a detailed validation "
            "report **in Chinese (简体中文)** summarizing:\n"
            "1. 技术验证结果 (构建、测试、运行时)\n"
            "2. 各需求的实现验证情况\n"
            "3. 用户体验观察和发现的问题\n"
            "4. 具体的修复建议\n\n"
            "Be detailed about what you tested, what passed, what "
            "failed, and include exact error messages. "
            "Technical terms and code can remain in English, "
            "but all descriptions and explanations must be in Chinese.\n"
        )

        # Inject Playwright env so Claude CLI subprocess can find it
        os.environ.setdefault(
            "PLAYWRIGHT_BROWSERS_PATH", "/opt/playwright-browsers",
        )
        os.environ.setdefault(
            "NODE_PATH", "/usr/local/lib/node_modules",
        )

        from claude_runner import ClaudeRunner
        runner = ClaudeRunner(sse=self.sse)
        mcp_json = self._build_cli_mcp_config(phase="acceptance-validation")
        result = await runner.run(
            val_prompt,
            cwd=self.workspace.repo_dir,
            model=cli_config.get("model", ""),
            max_turns=0, idle_timeout=300,
            mcp_config=mcp_json,
            api_key=cli_config.get("anthropic_api_key", ""),
            base_url=cli_config.get("anthropic_base_url", ""),
            phase="acceptance-validation",
            disable_thinking=cli_config.get("disable_thinking", False),
        )
        # Store usage for caller to accumulate
        self._validation_usage = result.usage
        return result.text

    # ------------------------------------------------------------------
    # MCP config for CLI runs
    # ------------------------------------------------------------------

    def _build_cli_mcp_config(self, phase: str = "acceptance") -> str:
        """Build MCP config JSON for CLI runs with reflection support.

        Mirrors the agent execution path
        (``ContainerOrchestrator._build_agent_mcp_config``): includes
        the **reflection** MCP server so that self-test / acceptance CLI
        processes have the same self-awareness and anti-loop capabilities
        as regular agents.

        Returns:
            JSON string suitable for ``claude --mcp-config``.
        """
        servers: dict[str, Any] = {}

        # Inherit global MCP servers (from container MCP_CONFIG env)
        global_mcp = os.environ.get("MCP_CONFIG", "")
        if global_mcp:
            try:
                global_cfg = json.loads(global_mcp)
                servers.update(global_cfg.get("mcpServers", {}))
            except (json.JSONDecodeError, TypeError):
                pass

        # Reflection MCP — self-awareness, anti-loop, shared learnings
        servers["reflection"] = {
            "command": "python3",
            "args": ["-m", "reflection.server"],
            "env": {
                "AGENT_ID": phase,
                "SHARED_DIR": self._shared_dir or "/workspace/shared",
                "TASK_START_TIME": str(time.time()),
            },
        }

        # Playwright MCP — headless browser for acceptance validation
        # Uses pre-installed @playwright/mcp + chromium in the container.
        # env must include NODE_PATH so the MCP server process can find
        # the globally-installed playwright module.
        servers["playwright"] = {
            "command": "npx",
            "args": ["@playwright/mcp", "--headless"],
            "env": {
                "PLAYWRIGHT_BROWSERS_PATH": "/opt/playwright-browsers",
                "NODE_PATH": "/usr/local/lib/node_modules",
                "HOME": os.environ.get("HOME", "/home/node"),
            },
        }

        return json.dumps({"mcpServers": servers}, ensure_ascii=False)

    # ------------------------------------------------------------------
    # Claude CLI runner
    # ------------------------------------------------------------------

    async def _run_claude_cli(
        self,
        prompt: str,
        llm_config: dict,
        max_turns: int = 200,
        idle_timeout: int = 300,
        timeout: int = 0,
        sse_node: str = "",
        sse_agent: str = "",
    ) -> tuple[str, int]:
        """Run Claude Code CLI and return (full_text, return_code).

        Args:
            prompt: The prompt to send to Claude CLI.
            llm_config: LLM configuration dict.
            max_turns: Max agentic turns for the CLI.
            idle_timeout: Kill process if no stdout for this many seconds.
            timeout: Hard timeout (0 = no hard timeout, use idle only).
            sse_node: SSE node identifier for status events.
            sse_agent: SSE agent name for status events.

        Returns:
            Tuple of (extracted text output, process return code).
        """
        cmd_parts = [
            "claude",
            "--print",
            "--verbose",
            "--output-format", "stream-json",
            "--include-partial-messages",
            "--max-turns", str(max_turns),
            "--dangerously-skip-permissions",
        ]
        model = llm_config.get("model", "")
        if model:
            cmd_parts.extend(["--model", model])

        # Attach reflection MCP — same self-awareness infra as agents
        mcp_json = self._build_cli_mcp_config(
            phase=sse_agent or "cli",
        )
        cmd_parts.extend(["--mcp-config", mcp_json])

        env = {**os.environ}
        if llm_config.get("anthropic_api_key"):
            env["ANTHROPIC_API_KEY"] = llm_config["anthropic_api_key"]
        if llm_config.get("anthropic_base_url"):
            env["ANTHROPIC_BASE_URL"] = llm_config["anthropic_base_url"]
        if llm_config.get("disable_thinking"):
            env["CLAUDE_CODE_DISABLE_THINKING"] = "1"

        # China VPC mirror env vars are set in the Dockerfile (ENV block)
        # and inherited by all subprocesses. No need to duplicate here.

        logger.info(
            "Claude CLI: max_turns=%d, timeout=%d, cwd=%s, model=%s, prompt_len=%d",
            max_turns, timeout, self.workspace.repo_dir,
            llm_config.get("model", ""), len(prompt),
        )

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

        output_lines: list[str] = []
        text_chunks: list[str] = []
        _start_time = asyncio.get_event_loop().time()
        _last_activity = _start_time
        _turn_count = 0
        _tool_count = 0
        _loop_reason = ""
        _recent_window: list[dict] = []

        async def _read_stream() -> bytes:
            nonlocal _last_activity, _turn_count, _tool_count, _loop_reason
            stderr_chunks: list[bytes] = []

            async def _drain_stderr() -> None:
                try:
                    while True:
                        chunk = await asyncio.wait_for(
                            proc.stderr.read(4096), timeout=0.1
                        )
                        if not chunk:
                            break
                        stderr_chunks.append(chunk)
                except (asyncio.TimeoutError, Exception):
                    pass

            # Read in chunks instead of readline() to avoid
            # asyncio LimitOverrunError on large JSON lines.
            buf = b""
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    break
                _last_activity = asyncio.get_event_loop().time()
                buf += chunk
                while b"\n" in buf:
                    raw_line, buf = buf.split(b"\n", 1)
                    decoded = raw_line.decode("utf-8", errors="replace").rstrip()
                    if not decoded:
                        continue
                    output_lines.append(decoded)

                    try:
                        evt = json.loads(decoded)
                    except (json.JSONDecodeError, ValueError):
                        continue

                    # ── Observability: log each tool call ──
                    etype = evt.get("type", "")
                    if etype == "assistant" and "message" in evt:
                        msg = evt["message"]
                        for block in msg.get("content", []):
                            if block.get("type") == "tool_use":
                                _tool_count += 1
                                _turn_count += 1
                                name = block.get("name", "?")
                                desc = _format_tool_desc(
                                    name, block.get("input", {}),
                                )
                                elapsed = _last_activity - _start_time
                                logger.info(
                                    "[CLI turn %d] %s → %s (%.0fs)",
                                    _turn_count, name, desc[:120],
                                    elapsed,
                                )

                                # ── Real-time monitoring ──
                                self.sse.on_progress(
                                    phase="cli_activity",
                                    message=(
                                        f"[Turn {_turn_count}] "
                                        f"{name} → {desc[:100]} "
                                        f"({elapsed:.0f}s)"
                                    ),
                                )

                                # ── Circuit breaker ──
                                _recent_window.append({
                                    "name": name, "desc": desc,
                                })
                                if len(_recent_window) > _LOOP_WINDOW:
                                    _recent_window.pop(0)
                                is_loop, reason = _detect_loop(
                                    _recent_window,
                                )
                                if is_loop:
                                    _loop_reason = reason
                                    logger.warning(
                                        "Circuit breaker: %s "
                                        "(turn %d, %.0fs elapsed)",
                                        reason, _turn_count, elapsed,
                                    )
                                    self.sse.on_progress(
                                        phase="cli_activity",
                                        message=(
                                            f"⚠️ 循环检测: {reason}，"
                                            f"正在中断并换策略..."
                                        ),
                                    )
                                    proc.kill()
                                    await proc.wait()
                                    return b""

                            elif block.get("type") == "text":
                                text_chunks.append(block["text"])

                    if sse_node and sse_agent:
                        self._emit_sse(evt, text_chunks, sse_node, sse_agent)

            await _drain_stderr()
            await proc.wait()
            return b"".join(stderr_chunks)

        async def _idle_watchdog() -> None:
            """Kill process only when idle (no stdout) for too long."""
            nonlocal _last_activity
            check_count = 0
            while proc.returncode is None:
                await asyncio.sleep(30)
                idle = asyncio.get_event_loop().time() - _last_activity
                check_count += 1
                # Heartbeat every 2 minutes
                if check_count % 4 == 0:
                    elapsed = asyncio.get_event_loop().time() - _start_time
                    logger.info(
                        "[CLI heartbeat] %.0fs elapsed, %d turns, "
                        "%d tools, idle=%ds/%ds",
                        elapsed, _turn_count, _tool_count,
                        int(idle), idle_timeout,
                    )
                if idle >= idle_timeout:
                    elapsed = asyncio.get_event_loop().time() - _start_time
                    logger.warning(
                        "Claude CLI idle for %ds (no output), killing. "
                        "Total: %.0fs elapsed, %d turns, %d tools",
                        int(idle), elapsed, _turn_count, _tool_count,
                    )
                    proc.kill()
                    await proc.wait()
                    return

        read_task = asyncio.create_task(_read_stream())
        watchdog_task = asyncio.create_task(_idle_watchdog())

        try:
            done, pending = await asyncio.wait(
                {read_task, watchdog_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in pending:
                t.cancel()
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass

            if read_task in done:
                stderr_bytes = read_task.result()
            else:
                # Watchdog killed the process
                logger.warning(
                    "Claude CLI killed by idle watchdog, "
                    "collected %d text chunks",
                    len(text_chunks),
                )
                partial = "\n".join(text_chunks)
                if not partial.strip():
                    raw_output = "\n".join(output_lines)
                    partial = self._extract_text_from_stream_json(raw_output)
                return partial, -1

            # ── Circuit breaker: loop detected → return special code ──
            if _loop_reason:
                partial = "\n".join(text_chunks)
                if not partial.strip():
                    raw_output = "\n".join(output_lines)
                    partial = self._extract_text_from_stream_json(raw_output)
                return (
                    f"LOOP_DETECTED: {_loop_reason}\n{partial[-500:]}"
                ), _LOOP_RC
        except Exception:
            proc.kill()
            await proc.wait()
            partial = "\n".join(text_chunks)
            if not partial.strip():
                raw_output = "\n".join(output_lines)
                partial = self._extract_text_from_stream_json(raw_output)
            return partial, -1

        if proc.returncode != 0:
            stderr_text = stderr_bytes.decode("utf-8", errors="replace")
            logger.warning(
                "Claude CLI returned rc=%d, stderr=%s",
                proc.returncode, stderr_text[:500],
            )

        elapsed = asyncio.get_event_loop().time() - _start_time
        logger.info(
            "Claude CLI completed: rc=%d, %.1fs elapsed, "
            "%d turns, %d tools, %d text chunks, %d output lines",
            proc.returncode, elapsed,
            _turn_count, _tool_count,
            len(text_chunks), len(output_lines),
        )

        full_text = "\n".join(text_chunks)
        if not full_text.strip():
            raw_output = "\n".join(output_lines)
            full_text = self._extract_text_from_stream_json(raw_output)

        return full_text, proc.returncode

    # ------------------------------------------------------------------
    # Scoring
    # ------------------------------------------------------------------

    async def _score_via_tool_call(
        self,
        validation_text: str,
        requirements_block: str,
        req_ids: list[str],
        llm_config: dict,
    ) -> dict[str, Any]:
        """Score acceptance results via OpenAI-compatible function calling.

        Falls back to ``_parse_acceptance_output`` on failure.

        Args:
            validation_text: Free-form text from the Claude Code CLI run.
            requirements_block: Formatted requirements for context.
            req_ids: List of requirement IDs.
            llm_config: LLM config (should be acceptance-specific).

        Returns:
            Acceptance result dict with score, status, checks, etc.
        """
        if not validation_text.strip():
            return {
                "status": "error",
                "score": 0,
                "recommendations": ["No validation output to score"],
            }

        # Build per-requirement properties for the tool schema
        per_req_props = {}
        for rid in req_ids:
            per_req_props[rid] = {
                "type": "object",
                "properties": {
                    "score": {
                        "type": "integer",
                        "description": f"Score for requirement {rid} (0-100)",
                    },
                    "passed": {"type": "boolean"},
                    "reason": {"type": "string"},
                },
                "required": ["score", "passed", "reason"],
            }

        tool_def = {
            "name": "submit_acceptance_result",
            "description": (
                "Submit the structured acceptance validation result. "
                "You MUST call this tool with the scoring."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "score": {
                        "type": "integer",
                        "description": (
                            "Overall score 0-100. "
                            "90-100=passed, 50-89=partial, 0-49=failed. "
                            "Runtime errors → <40. "
                            "Critical build failures → <50."
                        ),
                    },
                    "status": {
                        "type": "string",
                        "enum": ["passed", "partial", "failed"],
                    },
                    "checks": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "phase": {
                                    "type": "string",
                                    "enum": [
                                        "technical",
                                        "fulfillment",
                                        "user_experience",
                                    ],
                                },
                                "passed": {"type": "boolean"},
                                "reason": {"type": "string"},
                            },
                            "required": [
                                "name", "phase", "passed", "reason",
                            ],
                        },
                    },
                    "per_requirement": {
                        "type": "object",
                        "properties": per_req_props,
                    } if per_req_props else {
                        "type": "object",
                        "additionalProperties": {
                            "type": "object",
                            "properties": {
                                "score": {"type": "integer"},
                                "passed": {"type": "boolean"},
                                "reason": {"type": "string"},
                            },
                        },
                    },
                    "user_experience": {
                        "type": "object",
                        "properties": {
                            "environment": {"type": "string"},
                            "findings": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "visual_issues": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "score": {"type": "integer"},
                        },
                        "required": ["score"],
                    },
                    "recommendations": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                },
                "required": [
                    "score", "status", "checks", "recommendations",
                    "user_experience",
                ],
            },
        }

        # Include contracts in scoring context so LLM scores
        # against the agreed specs, not its own assumptions.
        _raw = self._load_contracts_section(max_chars=2000)
        _scoring_contracts = ""
        if _raw:
            _scoring_contracts = (
                "## API Contracts (agreed during planning)\n\n"
                f"{_raw}\n\n"
            )

        scoring_prompt = (
            "You are a QA scoring engine. Based on the validation report "
            "below, call the `submit_acceptance_result` tool with "
            "accurate scores.\n\n"
            "**IMPORTANT: ALL text fields (reason, recommendations, "
            "check names, findings, visual_issues) MUST be written in "
            "Chinese (简体中文). Technical terms and code identifiers "
            "can remain in English.**\n\n"
            f"## Requirements\n\n{requirements_block}\n\n"
            + _scoring_contracts
            + f"## Validation Report\n\n{validation_text[-6000:]}\n\n"
            "## Scoring Rules\n\n"
            "- Overall score 90-100 = passed, 50-89 = partial, 0-49 = failed\n"
            "- Runtime errors (JS exceptions, Python tracebacks, "
            "build failures) → overall score < 40\n"
            "- Critical technical failures → overall score < 50\n"
            "- UX score weighs 30% of overall\n"
            "- Non-functional interactive features = failure, not 95%\n"
            "- Be specific in recommendations — include exact errors\n\n"
            "## Browser Validation Evidence\n\n"
            "The framework captures screenshots BEFORE validation runs. "
            "If the validation report mentions screenshots or page "
            "content extraction, that IS browser evidence — score UX "
            "based on visual quality observed in those screenshots.\n\n"
            "If the report contains ONLY code review + curl without "
            "ANY visual/page evidence:\n"
            "- UX score should be low (10-30) but not necessarily 0\n"
            "- Deduct points for lack of visual verification\n"
            "- Add recommendation: '需要进行浏览器渲染验证'\n"
        )

        try:
            import anthropic

            accept_cfg = self.config.get("acceptance_llm_config") or llm_config
            base_url = accept_cfg.get("anthropic_base_url", "")
            api_key = accept_cfg.get("anthropic_api_key", "")
            model = (
                accept_cfg.get("scoring_model")
                or accept_cfg.get("model", "")
            )

            if not base_url or not api_key or not model:
                logger.warning(
                    "Acceptance LLM config incomplete, falling back to parse"
                )
                return self._parse_acceptance_output(validation_text)

            _retry_count = 0
            client = anthropic.AsyncAnthropic(
                base_url=base_url, api_key=api_key,
            )

            # Scoring is a structured extraction task — thinking adds
            # latency without benefit.  Disabling thinking also unlocks
            # tool_choice=tool on DashScope (qwen), which guarantees the
            # model calls submit_acceptance_result instead of responding
            # with plain text.  Tested: all providers work with
            # thinking=disabled + tool_choice=tool.
            create_kwargs = dict(
                model=model,
                max_tokens=4096,
                messages=[
                    {"role": "user", "content": scoring_prompt},
                ],
                tools=[tool_def],
                tool_choice={
                    "type": "tool",
                    "name": "submit_acceptance_result",
                },
                thinking={"type": "disabled"},
            )

            response = await asyncio.wait_for(
                client.messages.create(**create_kwargs),
                timeout=60,
            )

            # Extract tool_use block from response content
            tool_input = None
            for block in response.content:
                if block.type == "tool_use" and block.name == "submit_acceptance_result":
                    tool_input = block.input
                    break

            if not tool_input:
                text_content = " ".join(
                    b.text for b in response.content if b.type == "text"
                )
                logger.warning(
                    "No tool_use in response, falling back to parse. "
                    "content=%s",
                    text_content[:500],
                )
                return self._parse_acceptance_output(validation_text)

            # Unwrap DashScope raw_arguments if needed
            from orchestration.container_orchestrator import _unwrap_tool_input
            tool_input = _unwrap_tool_input(tool_input)

            data = tool_input if isinstance(tool_input, dict) else json.loads(tool_input)

            # Detect unwrap failure: data still has raw_arguments but no score
            if "raw_arguments" in data and "score" not in data:
                import re as _re
                raw_str = str(data["raw_arguments"])
                score_match = _re.search(r'"score"\s*:\s*(\d+)', raw_str)
                if score_match:
                    logger.warning(
                        "raw_arguments unwrap failed, extracting score "
                        "via regex: %s", score_match.group(1),
                    )
                    return self._parse_acceptance_output(raw_str)

            # Normalise score to 0.0-1.0
            score = data.get("score", 0)
            if isinstance(score, (int, float)) and score > 1:
                score = score / 100.0
            data["score"] = score

            logger.info(
                "Acceptance scored via tool_use: score=%s, status=%s",
                data.get("score"), data.get("status"),
            )

            # Retry if per_requirement is missing/empty — LLM sometimes
            # omits it on first call (especially qwen).
            per_req = data.get("per_requirement", {})
            if not per_req and _retry_count < 1:
                logger.warning(
                    "Scoring tool_use returned empty per_requirement, "
                    "retrying (%d/1)...", _retry_count,
                )
                _retry_count += 1
                # Retry with explicit instruction
                retry_prompt = (
                    f"Your previous scoring was missing per_requirement. "
                    f"Call submit_acceptance_result again with the SAME "
                    f"score ({data.get('score')}) and status "
                    f"({data.get('status')}) but this time INCLUDE "
                    f"per_requirement with a score for EACH requirement."
                )
                response = await asyncio.wait_for(
                    client.messages.create(
                        model=model,
                        max_tokens=4096,
                        messages=[
                            {"role": "user", "content": scoring_prompt},
                            {"role": "assistant", "content": [
                                {"type": "tool_use", "id": "retry",
                                 "name": "submit_acceptance_result",
                                 "input": data},
                            ]},
                            {"role": "user", "content": [
                                {"type": "tool_result", "tool_use_id": "retry",
                                 "content": retry_prompt},
                            ]},
                        ],
                        tools=[tool_def],
                    ),
                    timeout=60,
                )
                for block in response.content:
                    if (block.type == "tool_use"
                            and block.name == "submit_acceptance_result"):
                        retry_data = _unwrap_tool_input(block.input)
                        if isinstance(retry_data, dict):
                            retry_per = retry_data.get("per_requirement", {})
                            if retry_per:
                                data["per_requirement"] = retry_per
                                # Also merge other fields the first
                                # call may have omitted
                                for key in ("user_experience", "checks",
                                            "recommendations", "score",
                                            "status"):
                                    if retry_data.get(key) and not data.get(key):
                                        data[key] = retry_data[key]
                                logger.info(
                                    "Retry succeeded: got %d per_requirement",
                                    len(retry_per),
                                )
                        break

            return data

        except Exception as exc:
            # If we already got a valid tool_use score before the
            # retry failed, use it rather than falling back to text
            # parsing (which often fails → score=0).
            if data and isinstance(data, dict) and data.get("score"):
                logger.warning(
                    "Per-requirement retry failed (%s), keeping "
                    "tool_use score=%.2f",
                    exc, data.get("score", 0),
                )
                return data
            logger.warning(
                "Tool-call scoring failed (%s), falling back to parse",
                exc,
            )
            return self._parse_acceptance_output(validation_text)

    @staticmethod
    def _parse_acceptance_output(output: str) -> dict[str, Any]:
        """Extract JSON acceptance result from Claude Code output."""
        # Strip <think>...</think> blocks (reasoning models like MiniMax)
        output = re.sub(r"<think>.*?</think>", "", output, flags=re.DOTALL).strip()

        # Try to find JSON block
        json_match = re.search(
            r"```(?:json)?\s*\n(.*?)\n```", output, re.DOTALL
        )
        if json_match:
            try:
                data = json.loads(json_match.group(1))
                score = data.get("score", 0)
                if isinstance(score, (int, float)) and score > 1:
                    score = score / 100.0
                data["score"] = score
                return data
            except json.JSONDecodeError:
                pass

        # Fallback: try parsing entire output as JSON
        try:
            data = json.loads(output.strip())
            score = data.get("score", 0)
            if isinstance(score, (int, float)) and score > 1:
                score = score / 100.0
            data["score"] = score
            return data
        except (json.JSONDecodeError, ValueError):
            pass

        # Fallback: try to find any JSON object in output
        json_obj_match = re.search(
            r'\{\s*"score"\s*:', output, re.DOTALL
        )
        if json_obj_match:
            start = json_obj_match.start()
            depth = 0
            for i in range(start, len(output)):
                if output[i] == '{':
                    depth += 1
                elif output[i] == '}':
                    depth -= 1
                    if depth == 0:
                        try:
                            data = json.loads(output[start:i + 1])
                            score = data.get("score", 0)
                            if isinstance(score, (int, float)) and score > 1:
                                score = score / 100.0
                            data["score"] = score
                            return data
                        except json.JSONDecodeError:
                            break

        # Fallback: extract score from natural language
        # Match English ("score: 67") and Chinese ("总体评分: 67/100",
        # "总分: 67") formats commonly found in validation reports.
        score_match = re.search(
            r'(?:overall\s+)?(?:score|总体?评分|总分)[:\s*]+(\d+)',
            output, re.IGNORECASE,
        )
        if score_match:
            raw_score = int(score_match.group(1))
            score = raw_score / 100.0 if raw_score > 1 else raw_score
            status = (
                "passed" if score >= 0.9
                else "partial" if score >= 0.5
                else "failed"
            )
            logger.info(
                "Acceptance: extracted score %s from text fallback",
                score,
            )
            return {
                "status": status,
                "score": score,
                "recommendations": [],
                "raw_output": output[:2000],
            }

        # Could not parse
        return {
            "status": "error",
            "score": 0.0,
            "recommendations": [
                "Could not parse acceptance output",
                output[:500],
            ],
            "raw_output": output[:2000],
        }

    # ------------------------------------------------------------------
    # Context building
    # ------------------------------------------------------------------

    def _load_contracts_section(self, max_chars: int = 4000) -> str:
        """Load all contract files from shared/contracts/ as markdown.

        Reads every file in the contracts directory (not just
        api_spec.json) so that agent-added contracts are included.

        Returns:
            Formatted markdown string, or empty string if no contracts.
        """
        if not self._shared_dir:
            return ""
        contracts_dir = os.path.join(self._shared_dir, "contracts")
        if not os.path.isdir(contracts_dir):
            return ""

        parts: list[str] = []
        total = 0
        try:
            for fname in sorted(os.listdir(contracts_dir)):
                fpath = os.path.join(contracts_dir, fname)
                if not os.path.isfile(fpath) or fname.startswith("_"):
                    continue
                with open(fpath, encoding="utf-8") as f:
                    content = f.read().strip()
                if not content:
                    continue
                ext = os.path.splitext(fname)[1]
                lang = "json" if ext == ".json" else "markdown"
                chunk = f"### {fname}\n```{lang}\n{content}\n```"
                if total + len(chunk) > max_chars:
                    break
                parts.append(chunk)
                total += len(chunk)
        except Exception:
            pass
        return "\n\n".join(parts)

    def _build_reference_context(self) -> str:
        """Build reference materials context for acceptance prompt.

        Reads the references index and prototype summaries so the
        acceptance validator can check deliverables against original
        user documents and design prototypes.

        Returns:
            Prompt section string (may be empty if no materials exist).
        """
        parts: list[str] = []

        refs_index = os.path.join(
            self._shared_dir, "references", "_index.md"
        )
        if os.path.isfile(refs_index):
            try:
                with open(refs_index, encoding="utf-8") as f:
                    index_content = f.read()
                parts.append(
                    "## User Reference Materials\n\n"
                    "The user provided the following reference documents. "
                    "Verify that the delivered code fulfills requirements "
                    "and constraints described in these documents.\n\n"
                    f"{index_content}\n"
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
                    parts.append(
                        "## Design Prototypes\n\n"
                        "UI/UX prototypes from the requirement phase. "
                        "Verify that the frontend implementation matches "
                        "these designs (pages, layout, components).\n\n"
                        + "\n\n---\n\n".join(proto_parts)
                        + "\n"
                    )

        if not parts:
            return ""
        return "\n".join(parts) + "\n"

    # ------------------------------------------------------------------
    # SSE emission
    # ------------------------------------------------------------------

    def _emit_sse(
        self,
        evt: dict[str, Any],
        text_chunks: list[str],
        node_id: str,
        agent_name: str,
    ) -> None:
        """Parse a single stream-json event and emit SSE for observability."""
        evt_type = evt.get("type", "")

        if evt_type == "assistant" and evt.get("message"):
            content = evt["message"].get("content", [])
            if isinstance(content, str):
                if content:
                    text_chunks.append(content)
                    self.sse.on_agent_status(
                        node_id, agent_name, "working",
                        message=f"[{agent_name}] [thinking]{content[:300]}",
                    )
                return

            for block in content:
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type", "")

                if block_type == "text":
                    text = block.get("text", "")
                    if text:
                        text_chunks.append(text)
                        self.sse.on_agent_status(
                            node_id, agent_name, "working",
                            message=(
                                f"[{agent_name}] [thinking]"
                                f"{text[:300]}"
                            ),
                        )
                elif block_type == "tool_use":
                    tool_name = block.get("name", "unknown")
                    tool_input = block.get("input", {})
                    desc = _format_tool_desc(tool_name, tool_input)
                    self.sse.on_tool_event(
                        node_id, agent_name,
                        tool_name, desc,
                        subtype="tool_call",
                    )

        elif evt_type == "user" and evt.get("message"):
            content = evt["message"].get("content", [])
            for block in content:
                if (
                    isinstance(block, dict)
                    and block.get("type") == "tool_result"
                ):
                    is_error = block.get("is_error", False)
                    # Extract tool_result text for scoring context
                    tr_content = block.get("content", "")
                    if isinstance(tr_content, list):
                        tr_text = "\n".join(
                            b.get("text", "")
                            for b in tr_content
                            if isinstance(b, dict) and b.get("type") == "text"
                        )
                    elif isinstance(tr_content, str):
                        tr_text = tr_content
                    else:
                        tr_text = ""
                    if tr_text:
                        # Cap each tool result to avoid bloating context
                        text_chunks.append(tr_text[:2000])
                    self.sse.on_tool_event(
                        node_id, agent_name,
                        "", f"Result: {'error' if is_error else 'ok'}",
                        subtype="tool_result",
                        success=not is_error,
                    )

        elif evt_type == "result":
            result_text = evt.get("result", "")
            if isinstance(result_text, str) and result_text:
                text_chunks.append(result_text)

    # ------------------------------------------------------------------
    # Report generation
    # ------------------------------------------------------------------

    def _upload_report(
        self,
        validation_text: str,
        acceptance: dict[str, Any],
        requirements_block: str,
    ) -> str:
        """Generate Markdown acceptance report and upload to S3.

        Args:
            validation_text: Raw text output from the validation CLI.
            acceptance: Structured acceptance result dict.
            requirements_block: Formatted requirements text.

        Returns:
            S3 key of the uploaded report, or empty string on failure.
        """
        # Upload using direct cloud SDK — container may not have backend.cloud_storage
        def _upload_bytes(key: str, data: bytes, content_type: str) -> bool:
            try:
                from backend.cloud_storage import upload_object
                return upload_object(key, data, content_type)
            except ImportError:
                pass
            # Fallback: direct OSS/S3 upload (for container environment)
            provider = os.environ.get("CLOUD_PROVIDER", "aws")
            try:
                if provider == "aliyun":
                    import oss2
                    auth = oss2.Auth(
                        os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_ID", ""),
                        os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_SECRET", ""),
                    )
                    bucket = oss2.Bucket(
                        auth,
                        os.environ.get("OSS_ENDPOINT", "https://oss-cn-hangzhou.aliyuncs.com"),
                        os.environ.get("OSS_BUCKET_NAME", os.environ.get("S3_BUCKET", "pro-hive")),
                    )
                    bucket.put_object(key, data, headers={"Content-Type": content_type})
                    return True
                else:
                    import boto3
                    s3 = boto3.client("s3")
                    s3.put_object(
                        Bucket=os.environ.get("S3_BUCKET", "hivecore-media-1766251565"),
                        Key=key, Body=data, ContentType=content_type,
                    )
                    return True
            except Exception as exc:
                logger.warning("Report upload failed: %s", exc)
                return False

        score = acceptance.get("score", 0)
        status = acceptance.get("status", "unknown")
        score_pct = int(score * 100) if isinstance(score, float) and score <= 1 else score

        lines = [
            "# 验收报告",
            "",
            f"**总分**: {score_pct}% | **状态**: {status}",
            "",
            "---",
            "",
            "## 需求",
            "",
            requirements_block,
            "",
        ]

        # Per-requirement results
        per_req = acceptance.get("per_requirement", {})
        if per_req:
            lines.append("## 各需求验收结果")
            lines.append("")
            lines.append("| 需求 | 得分 | 通过 | 说明 |")
            lines.append("|------|------|------|------|")
            for rid, rdata in per_req.items():
                if not isinstance(rdata, dict) or rid == "scaffold":
                    continue
                rscore = rdata.get("score", 0)
                if isinstance(rscore, float) and rscore <= 1:
                    rscore = int(rscore * 100)
                passed = "✅" if rdata.get("passed") else "❌"
                reason = rdata.get("reason", "").replace("|", "\\|")
                lines.append(f"| {rid} | {rscore}% | {passed} | {reason} |")
            lines.append("")

        # Checks
        checks = acceptance.get("checks", [])
        if checks:
            lines.append("## 检查项")
            lines.append("")
            lines.append("| 检查 | 阶段 | 通过 | 说明 |")
            lines.append("|------|------|------|------|")
            for c in checks:
                name = c.get("name", "")
                phase = c.get("phase", "")
                passed = "✅" if c.get("passed") else "❌"
                reason = c.get("reason", "").replace("|", "\\|")
                lines.append(f"| {name} | {phase} | {passed} | {reason} |")
            lines.append("")

        # UX
        ux = acceptance.get("user_experience", {})
        if ux:
            ux_score = ux.get("score", "N/A")
            if isinstance(ux_score, float) and ux_score <= 1:
                ux_score = int(ux_score * 100)
            lines.append(f"## 用户体验 (得分: {ux_score}%)")
            lines.append("")
            if ux.get("environment"):
                lines.append(f"**验证工具**: {ux['environment']}")
                lines.append("")
            for finding in ux.get("findings", []):
                lines.append(f"- {finding}")
            for issue in ux.get("visual_issues", []):
                lines.append(f"- ⚠️ {issue}")
            lines.append("")

        # Recommendations
        recs = acceptance.get("recommendations", [])
        if recs:
            lines.append("## 改进建议")
            lines.append("")
            for rec in recs:
                lines.append(f"- {rec}")
            lines.append("")

        # Raw validation output (truncated)
        if validation_text.strip():
            lines.append("## 详细验证过程")
            lines.append("")
            lines.append("```")
            lines.append(validation_text[-4000:])
            lines.append("```")

        md_content = "\n".join(lines)

        tenant_id = self.config.get("tenant_id", "")
        project_id = self.config.get("project_id", "")
        execution_round_id = self.config.get("execution_round_id", "")
        round_num = self.config.get("_current_round", 1)
        key = (
            f"deliveries/{tenant_id}/{project_id}/"
            f"{execution_round_id}/"
            f"reports/acceptance_report_round{round_num}_{status}.md"
        )

        try:
            if _upload_bytes(key, md_content.encode("utf-8"), "text/markdown; charset=utf-8"):
                logger.info("Acceptance report uploaded: %s", key)
                return key
            return ""
        except Exception as exc:
            logger.warning("Failed to upload acceptance report: %s", exc)
            return ""

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _build_artifact_desc(
        artifact_type: str,
        deliverables: list,
    ) -> str:
        """Build artifact description string for prompts."""
        artifact_desc = ""
        if artifact_type:
            artifact_desc = f"**Artifact type**: {artifact_type}\n"
        if deliverables:
            dl_lines = []
            for d in deliverables[:10]:
                if isinstance(d, dict):
                    dl_lines.append(
                        f"- {d.get('name', '?')} "
                        f"({d.get('format', '?')}): "
                        f"{d.get('description', '')}"
                    )
                else:
                    dl_lines.append(f"- {d}")
            artifact_desc += (
                "**Expected deliverables**:\n"
                + "\n".join(dl_lines)
                + "\n"
            )
        return artifact_desc

    @staticmethod
    @staticmethod
    def _recalculate_score(acceptance: dict[str, Any]) -> None:
        """Deterministic score calculation from per-requirement data.

        Formula:
            requirement_avg = mean(per_requirement scores)  [70% weight]
            ux_score        = acceptance.get("ux_score", 0) [30% weight]
            overall         = 0.7 * requirement_avg + 0.3 * ux_score

        If ux_score is missing (no browser validation), it defaults to 0
        and overall is capped at 70%.

        Status thresholds:
            >= 0.90 → passed
            >= 0.50 → partial
            <  0.50 → failed
        """
        per_req = acceptance.get("per_requirement", {})
        if not per_req:
            return  # no data to recalculate from

        # Requirement scores (average)
        req_scores = []
        for rid, rdata in per_req.items():
            if isinstance(rdata, dict):
                s = rdata.get("score", 0)
                if isinstance(s, (int, float)):
                    req_scores.append(min(s, 1.0))

        if not req_scores:
            return

        req_avg = sum(req_scores) / len(req_scores)

        # UX score (from LLM, 0-100 or 0-1)
        # Tool schema returns user_experience: {score: N}, also check
        # legacy ux_score field.
        ux_raw = acceptance.get("ux_score")
        if ux_raw is None:
            ux_obj = acceptance.get("user_experience")
            if isinstance(ux_obj, dict):
                ux_raw = ux_obj.get("score")
        if ux_raw is not None and isinstance(ux_raw, (int, float)):
            ux_score = ux_raw / 100.0 if ux_raw > 1 else ux_raw
        else:
            ux_score = 0.0  # no UX validation evidence

        # Weighted overall.
        # When UX evidence exists (even from curl/code-review without
        # Playwright), use the full 70/30 formula.  Only cap at 70%
        # when there is literally zero UX input (ux_raw is None).
        if ux_raw is not None and ux_raw > 0:
            overall = 0.7 * req_avg + 0.3 * ux_score
        else:
            # No UX evidence at all — score purely on requirements
            # but cap at 70% to signal missing visual validation.
            overall = min(req_avg, 0.70)

        # Determine status
        if overall >= 0.90:
            status = "passed"
        elif overall >= 0.50:
            status = "partial"
        else:
            status = "failed"

        old_score = acceptance.get("score", 0)
        acceptance["score"] = round(overall, 2)
        acceptance["status"] = status

        if abs(old_score - overall) > 0.02:
            logger.info(
                "Score recalculated: LLM=%.0f%% → deterministic=%.0f%% "
                "(req_avg=%.0f%%, ux=%.0f%%)",
                old_score * 100, overall * 100,
                req_avg * 100, ux_score * 100,
            )

    @staticmethod
    def _post_process_per_requirement(acceptance: dict[str, Any]) -> None:
        """Normalise per-requirement scores and build targeted feedback."""
        per_req = acceptance.get("per_requirement", {})
        if not per_req:
            return

        for rid, rdata in per_req.items():
            if isinstance(rdata, dict):
                s = rdata.get("score", 0)
                if isinstance(s, (int, float)) and s > 1:
                    rdata["score"] = s / 100.0

        failed_reqs = [
            f"[{rid}] {rdata.get('reason', 'failed')}"
            for rid, rdata in per_req.items()
            if isinstance(rdata, dict)
            and not rdata.get("passed", True)
        ]
        if failed_reqs:
            existing_recs = acceptance.get("recommendations", [])
            acceptance["recommendations"] = (
                failed_reqs + existing_recs
            )

    @staticmethod
    def _extract_text_from_stream_json(raw: str) -> str:
        """Extract assistant text from stream-json output."""
        texts: list[str] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                texts.append(line)
                continue

            msg_type = obj.get("type", "")
            if msg_type == "assistant":
                msg = obj.get("message", {})
                content = msg.get("content", "")
                if isinstance(content, str):
                    texts.append(content)
                elif isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict):
                            texts.append(block.get("text", ""))
                        elif isinstance(block, str):
                            texts.append(block)
            elif msg_type == "result":
                result_text = obj.get("result", "")
                if isinstance(result_text, str):
                    texts.append(result_text)

        return "\n".join(texts)
