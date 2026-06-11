"""Claude Code subprocess runner (P-G.5 Stage 3).

Spawns ``claude-code`` with the official skill-creator skill loaded,
streams stdout, and parses ``[stage] <name> [k=v]*`` lines into stage
events that the caller forwards to SSE + DB. Non-stage lines are
written to the agent log file but don't trigger events.
"""
import logging
import os
import re
import shlex
import subprocess
import time
from typing import Callable

logger = logging.getLogger(__name__)


class AgentRunError(RuntimeError):
    """Claude Code subprocess exited non-zero."""


_STAGE_LINE = re.compile(
    rb'^\[stage\]\s+(?P<name>\w+)(?P<kv>(?:\s+\w+=\S+)*)\s*$',
)


def build_prompt(
    *,
    mode: str,
    reason: str,
    reuse_feedback: bool,
) -> str:
    """Compose the agent prompt for a unified_skill_pipeline run.

    The prompt is structured so Claude Code (with the official
    skill-creator skill loaded via /opt/skills/skill-creator/SKILL.md)
    knows which phase of the official flow to execute. The
    ``[stage] <name>`` log convention is also instructed here.

    Args:
        mode (`str`):
            'create' or 'evaluate'.
        reason (`str`):
            Free-text reason from the caller (R4 reason or wizard
            user description).
        reuse_feedback (`bool`):
            If True, agent should read workspace/feedback.json from
            the previous iteration.

    Returns:
        `str`:
            Full prompt body. About 500-1000 tokens.
    """
    workflow = _WORKFLOW_CREATE if mode == 'create' else _WORKFLOW_EVALUATE
    feedback_block = _FEEDBACK_PROMPT if reuse_feedback else ''
    return _PROMPT_TEMPLATE.format(
        mode=mode,
        reason=reason or '(none)',
        workflow=workflow,
        feedback_block=feedback_block,
    )


_PROMPT_TEMPLATE = """\
You are running inside the HiveCore preview-build worker. Your task
is to use the Anthropic official `skill-creator` skill (loaded from
/opt/skills/skill-creator/SKILL.md) to {mode} a HiveCore skill.

Context — reason for this run: {reason}

{workflow}

{feedback_block}

LOGGING CONVENTION — emit one stdout line at each stage boundary:
  [stage] <name> [key=value ...]
Valid stage names (use these exact tokens):
  drafting_evals
  running_with_skill
  running_baseline
  grading
  aggregating
  rendering_viewer
  uploading
  done

Required outputs in the working directory before you exit:
  - benchmark.json    (from scripts.aggregate_benchmark)
  - review.html       (from eval-viewer/generate_review.py --static)
  - skill/SKILL.md    (mode=create only — the new skill draft)
  - skill/scripts/, skill/references/, etc. (mode=create only)

When done, print "[stage] done" and exit 0.
On any failure, print "[stage] error msg=<short>" and exit non-zero.
"""

_WORKFLOW_CREATE = """\
Phase: CREATE — the user has uploaded materials/ for inspiration. Follow
the full skill-creator flow:
  1. Capture intent from materials/ + reason
  2. Write skill/ directory with SKILL.md draft
  3. Create 3 test prompts in skill/evals/evals.json
  4. Run with_skill + without_skill subagents for each prompt (parallel)
  5. Grade outputs (use agents/grader.md)
  6. Aggregate benchmark.json
  7. Generate static eval-viewer HTML:
     python /opt/skills/skill-creator/eval-viewer/generate_review.py \\
       . --skill-name "$(jq -r .skill_name skill/evals/evals.json)" \\
       --benchmark benchmark.json \\
       --static review.html
"""

_WORKFLOW_EVALUATE = """\
Phase: EVALUATE — skill/SKILL.md already exists (already drafted by an
earlier round). Skip Capture Intent + Interview + Write. Start from:
  1. Read skill/SKILL.md
  2. Create 3 test prompts in skill/evals/evals.json
  3. Run with_skill + without_skill subagents (parallel)
  4. Grade outputs
  5. Aggregate benchmark.json
  6. Generate static review.html (same command as CREATE phase step 7)
"""

_FEEDBACK_PROMPT = """\
This is a RE-ITERATION. The previous run wrote feedback.json with the
user's comments. Read it FIRST. Use the feedback to improve
skill/SKILL.md (or its bundled scripts/references) before running the
new evals. Save the previous workspace to iteration-N-old/ for reference.
"""


def _parse_stage_line(line: bytes) -> tuple[str, dict] | None:
    """Parse a ``[stage] <name> [k=v]*`` stdout line.

    Args:
        line (`bytes`):
            Raw stdout line (may include trailing newline).

    Returns:
        `tuple[str, dict] | None`:
            ``(name, kv_dict)`` if matched, else None.
    """
    m = _STAGE_LINE.match(line.rstrip(b'\n'))
    if not m:
        return None
    name = m.group('name').decode()
    kv: dict = {}
    for tok in m.group('kv').decode().split():
        if '=' in tok:
            k, v = tok.split('=', 1)
            kv[k] = v
    return name, kv


def run_agent(
    *,
    workdir: str,
    prompt: str,
    on_stage: Callable[[str, dict | None], None],
    timeout: int,
    log_path: str | None = None,
) -> int:
    """Run Claude Code with the given prompt; stream stdout.

    Args:
        workdir (`str`):
            Directory the agent works in (cwd).
        prompt (`str`):
            System / user prompt (passed via --prompt or stdin).
        on_stage (`Callable[[str, dict | None], None]`):
            Callable invoked for every ``[stage] <name>`` line.
        timeout (`int`):
            Hard timeout in seconds.
        log_path (`str | None`, optional):
            Optional file to also tee raw stdout into.

    Returns:
        `int`:
            Exit code (0 on success).

    Raises:
        AgentRunError: On non-zero exit (after stage events are flushed).
    """
    # Claude Code CLI: non-interactive (-p/--print) mode.
    # Prompt is fed via stdin; workdir is set as subprocess cwd.
    # --add-dir grants tool access to the workspace directory.
    # No --timeout flag exists; deadline is enforced by the read loop below.
    cmd = [
        'claude',
        '--print',
        '--add-dir', workdir,
        '--allowed-tools', 'Bash,Write,Read,Task',
        '--dangerously-skip-permissions',
    ]

    env = os.environ.copy()
    # Claude CLI reads ANTHROPIC_API_KEY + ANTHROPIC_BASE_URL only (standard
    # Anthropic SDK env). SKILLS_CREATOR_LLM_* is the HiveCore override knob
    # — when set, override the canonical Anthropic vars so the claude
    # subprocess actually hits the override provider (e.g. dashscope
    # qwen3.5-plus) instead of the worker process default (e.g. bigmodel
    # GLM, which mangles tool_use serialization).
    _override_key = os.environ.get('SKILLS_CREATOR_LLM_API_KEY', '').strip()
    _override_base = os.environ.get('SKILLS_CREATOR_LLM_BASE_URL', '').strip()
    _override_model = os.environ.get('SKILLS_CREATOR_LLM_MODEL', '').strip()
    if _override_key and _override_base:
        env['ANTHROPIC_API_KEY'] = _override_key
        env['ANTHROPIC_BASE_URL'] = _override_base
        logger.info(
            '[preview-build] using SKILLS_CREATOR_LLM override: base=%s model=%s',
            _override_base, _override_model or '(default)',
        )
    if _override_model:
        cmd.extend(['--model', _override_model])

    logger.info('starting agent: %s', shlex.join(cmd))

    log_fh = open(log_path, 'wb') if log_path else None
    deadline = time.monotonic() + timeout

    proc = subprocess.Popen(
        cmd,
        cwd=workdir,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
    )
    try:
        # Send prompt + EOF
        if proc.stdin is not None:
            proc.stdin.write(prompt.encode('utf-8'))
            proc.stdin.close()

        # Stream stdout
        for line in proc.stdout:
            if log_fh:
                log_fh.write(line)
                log_fh.flush()
            parsed = _parse_stage_line(line)
            if parsed:
                stage, kv = parsed
                try:
                    on_stage(stage, kv)
                except Exception as exc:  # noqa: BLE001 — relay must not kill agent
                    logger.warning('on_stage callback failed: %s', exc)
            if time.monotonic() > deadline:
                proc.kill()
                raise AgentRunError(f'agent exceeded timeout {timeout}s')

        proc.wait(timeout=10)
    finally:
        if log_fh:
            log_fh.close()

    if proc.returncode != 0:
        raise AgentRunError(f'agent exited with non-zero exit code {proc.returncode}')
    return proc.returncode
