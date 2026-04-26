#!/bin/bash
# service-guard — PreToolUse hook (Bash matcher) v119.14.
#
# Reject commands that spawn detached processes without going through
# svc-start.  Language/framework-agnostic: we do NOT enumerate
# vite/next/uvicorn/gunicorn/tsx/etc.  We look for BEHAVIOR patterns
# that indicate "detach from the foreground shell":
#
#   - `nohup ...`                    (POSIX detach)
#   - `... &` at end of line/pipe   (bare background, not `&&`)
#   - `disown`                       (remove from job table)
#   - `setsid ...`                   (new session, detach)
#   - `tmux new-session -d`          (detached tmux)
#   - `screen -d -m`                 (detached screen)
#   - `exec ... &`                   (replace shell + background)
#
# Any of these, regardless of what they run, must instead go through
# `svc-start <name> <port> <cwd> <cmd...>` so supervisord owns the
# lifecycle.  Rationale: agent cannot manage its own long-running
# services reliably (orphans, port drift, PID loss, pkill collision
# with the A2A server).  supervisord does.
#
# Bypass: command starts with (or contains at top level) `svc-start`.
#
# Input: JSON on stdin ({tool_name, tool_input.command}).
# Exit 2 = block with stderr shown to LLM.  Exit 0 = allow.
# All failure modes degrade to exit 0 (silent skip) — do not break the
# agent over a hook bug.
set -u

INPUT=$(cat 2>/dev/null) || exit 0

TOOL_NAME=$(SG_INPUT="$INPUT" python3 -c "
import json, os, sys
try:
    d = json.loads(os.environ.get('SG_INPUT', ''))
    sys.stdout.write(str(d.get('tool_name', '')))
except Exception:
    pass
" 2>/dev/null) || exit 0

case "$TOOL_NAME" in
    Bash|bash|BashTool|bash_tool) ;;
    *) exit 0 ;;
esac

COMMAND=$(SG_INPUT="$INPUT" python3 -c "
import json, os, sys
try:
    d = json.loads(os.environ.get('SG_INPUT', ''))
    ti = d.get('tool_input', {}) or {}
    sys.stdout.write(str(ti.get('command', '') if isinstance(ti, dict) else ''))
except Exception:
    pass
" 2>/dev/null) || exit 0

[ -z "$COMMAND" ] && exit 0

# ── Bypass: any svc-start token in command line allows it ─────────────
# Match svc-start as a command token (not as substring of another
# identifier).  Covers "svc-start ..." at start, after ;/&&/|, or
# after env-var prefix like "PORT=3001 svc-start ...".
if printf '%s' "$COMMAND" | grep -qE '(^|[[:space:];&|])svc-start[[:space:]]'; then
    exit 0
fi

# ── Behavior-based detection (language-agnostic) ─────────────────────
REASON=""

# 1. nohup
if printf '%s' "$COMMAND" | grep -qE '(^|[[:space:];&|])nohup[[:space:]]'; then
    REASON="uses \`nohup\` to detach from shell"
fi

# 2. setsid
if [ -z "$REASON" ] && \
        printf '%s' "$COMMAND" | grep -qE '(^|[[:space:];&|])setsid[[:space:]]'; then
    REASON="uses \`setsid\` to detach from shell"
fi

# 3. disown (anywhere as a command token)
if [ -z "$REASON" ] && \
        printf '%s' "$COMMAND" | grep -qE '(^|[[:space:];&|])disown([[:space:]]|$)'; then
    REASON="uses \`disown\` to detach job"
fi

# 4. tmux new-session -d (detached)
if [ -z "$REASON" ] && \
        printf '%s' "$COMMAND" | grep -qE '(^|[[:space:];&|])tmux[[:space:]]+(new-session|new)[[:space:]].*-d'; then
    REASON="uses \`tmux new -d\` to run service detached"
fi

# 5. screen -d -m
if [ -z "$REASON" ] && \
        printf '%s' "$COMMAND" | grep -qE '(^|[[:space:];&|])screen[[:space:]]+.*-d[[:space:]]*-m'; then
    REASON="uses \`screen -dm\` to run service detached"
fi

# 6. bare `&` background (not `&&`, `&>`, `2>&1`).
# A bare ampersand detaches the preceding command from the foreground.
# We block ANY such use — svc-start owns backgrounding via supervisord.
# If the agent needs a short-lived parallel diagnostic, it can use
# subshells + wait, or run sequentially.  No whitelist: we'd rather
# reject a legitimate `curl ... &` than let a rogue `./myserver &`
# through.
if [ -z "$REASON" ]; then
    # Bare & detection: `&` followed by whitespace/newline/semicolon/end,
    # not preceded by `&` (would be `&&`), `>` (would be `&>` or `2>&1`),
    # or `|` (pipeline edge case).
    # Uses python3 for portable regex across GNU/BSD.
    HAS_BARE_AMP=$(printf '%s' "$COMMAND" | python3 -c "
import sys, re
cmd = sys.stdin.read()
# Look for bare & — not &&, not &>, not 2>&1, not >&1.
# Match: any & that is NOT preceded by & > | and IS followed by space/;/\$/newline
if re.search(r'(?<![&>|])&(?:\s|;|\$|\n|$)', cmd):
    print('YES')
" 2>/dev/null)
    if [ "$HAS_BARE_AMP" = "YES" ]; then
        REASON="ends with a bare \`&\` (backgrounds a process outside supervisord)"
    fi
fi

# 7. exec ... & (exec + background)
if [ -z "$REASON" ] && \
        printf '%s' "$COMMAND" | grep -qE '(^|[[:space:];&|])exec[[:space:]].*&([[:space:]]|$)'; then
    REASON="uses \`exec ... &\` to replace shell with background process"
fi

[ -z "$REASON" ] && exit 0

cat >&2 <<EOF
[service-guard] BLOCKED: this command $REASON without going through
svc-start.  Long-running services MUST be registered with supervisord
via svc-start so:
  - they auto-restart on crash
  - their port is validated against services.json (not framework default)
  - their logs are discoverable via \`svc-logs <name>\`
  - they do not orphan on agent-side pkill / circuit-breaker fires

Rewrite as:
  svc-start <name> \$MY_SERVICE_PORT <cwd> <command... --port \$MY_SERVICE_PORT>

Works for any language/framework (node, python, java, go, rust, etc.).
The point is NOT the framework — the point is supervisord takes over
lifecycle after your command exits.  Name+port+cwd come from
\`/workspace/shared/services.json\` (consensus-owned).

If you really need a short-lived background job (parallel curl, sleep
for a timer), use a whitelisted short-lived binary instead of spawning
a service.

Blocked command: $(printf '%s' "$COMMAND" | head -c 400)
EOF
exit 2
