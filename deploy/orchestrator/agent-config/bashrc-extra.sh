# ─────────────────────────────────────────────────────────────
# HiveCore agent shell helpers — service management
#
# `svc-*` (preferred): supervisord-backed service management with
#   - reliable PID tracking (no more "pkill -f pattern" misses
#     when java has multiple child procs, or maven/spring wrapper
#     launches a grandchild that pattern doesn't match)
#   - auto-restart on crash (crashed server restarts itself,
#     agent doesn't have to notice and re-launch)
#   - per-service stdout/stderr log files with rotation
#   - uniform interface across Java / Python / Node / Go / Rust
#
# `start-bg` / `stop-port` (legacy): kept for prompts that still
# reference them; forwards to the old nohup pattern.  Prefer svc-*
# for new work.
#
# Install is lazy (first call to svc-* triggers `pip install
# supervisor` via Aliyun mirror, ~5s) and cached via the sentinel
# /tmp/.supervisord-ready so subsequent shells skip.
# ─────────────────────────────────────────────────────────────

_svc_ensure_supervisord() {
    if [ -f /tmp/.supervisord-ready ]; then
        return 0
    fi
    if ! command -v supervisord >/dev/null 2>&1; then
        echo "[svc] installing supervisor via pip..." >&2
        pip install --quiet supervisor \
            -i https://mirrors.aliyun.com/pypi/simple/ \
            >/dev/null 2>&1 || {
            echo "[svc] pip install supervisor failed" >&2
            return 1
        }
    fi
    mkdir -p /tmp/supervisor /tmp/supervisor/conf.d
    cat > /tmp/supervisor/supervisord.conf <<'CONF'
[supervisord]
nodaemon=false
logfile=/tmp/supervisor/supervisord.log
pidfile=/tmp/supervisor/supervisord.pid
childlogdir=/tmp/supervisor
loglevel=info

[unix_http_server]
file=/tmp/supervisor/supervisor.sock

[supervisorctl]
serverurl=unix:///tmp/supervisor/supervisor.sock

[rpcinterface:supervisor]
supervisor.rpcinterface_factory=supervisor.rpcinterface:make_main_rpcinterface

[include]
files = /tmp/supervisor/conf.d/*.conf
CONF
    if ! supervisorctl -c /tmp/supervisor/supervisord.conf status \
            >/dev/null 2>&1; then
        supervisord -c /tmp/supervisor/supervisord.conf
        sleep 1
    fi
    touch /tmp/.supervisord-ready
    return 0
}

# svc-start <name> <port> <cwd> <command...>
#   Register + start a service under supervisord.  Auto-restarts on
#   crash.  Idempotent — re-calling updates config + restarts.
# Example:
#   svc-start backend 8000 /workspace/backend npm run start
svc-start() {
    _svc_ensure_supervisord || return 1
    local name="$1" port="$2" cwd="$3"
    shift 3
    local cmd="$*"
    if [ -z "$name" ] || [ -z "$cwd" ] || [ -z "$cmd" ]; then
        echo "Usage: svc-start <name> <port> <cwd> <command...>" >&2
        return 1
    fi

    # v119.13 — port allocation match against services.json.
    # Prevents port drift: if consensus allocates backend=3001 but
    # agent passes `svc-start backend 3005 ...`, reject instead of
    # silently registering the wrong port and failing supervisor
    # post-verify.  Skipped when services.json is absent (early
    # round startup before consensus writes it).
    local _svc_json="${WORKSPACE_DIR:-/workspace}/shared/services.json"
    if [ -f "$_svc_json" ] && [ -n "$name" ] && [ -n "$port" ] \
            && [ "$port" != "-" ]; then
        local _expected
        _expected=$(python3 - "$_svc_json" "$name" <<'PYEOF'
import json, sys
try:
    with open(sys.argv[1]) as f:
        data = json.load(f)
    svc = (data.get("services") or {}).get(sys.argv[2])
    if isinstance(svc, dict):
        p = svc.get("port")
        if p:
            print(p)
except Exception:
    pass
PYEOF
)
        if [ -n "$_expected" ] && [ "$port" != "$_expected" ]; then
            echo "[svc] FAIL: port $port does not match services.json allocation" >&2
            echo "[svc]   service: $name" >&2
            echo "[svc]   supplied port: $port" >&2
            echo "[svc]   allocated port: $_expected  ← USE THIS" >&2
            echo "[svc]   services.json: $_svc_json" >&2
            echo "[svc] Fix: svc-start $name $_expected $cwd <cmd... --port $_expected>" >&2
            echo "[svc] If you intentionally want a different port, change services.json" >&2
            echo "[svc] via ask_peer to the consensus owner — do not drift silently." >&2
            return 1
        fi

        # Also verify this agent is in services.<name>.agents (owner
        # check). Prevents role crossing — a frontend agent cannot
        # start a backend service even if it passes the correct
        # port. Skip if AGENT_ID unset (defensive).
        if [ -n "${AGENT_ID:-}" ]; then
            local _owner_check
            _owner_check=$(python3 - "$_svc_json" "$name" "$AGENT_ID" <<'PYEOF'
import json, sys
try:
    with open(sys.argv[1]) as f:
        data = json.load(f)
    svc = (data.get("services") or {}).get(sys.argv[2])
    if isinstance(svc, dict):
        agents = svc.get("agents") or []
        if sys.argv[3] in agents:
            print("OK")
        else:
            print("WRONG:" + ",".join(agents))
except Exception:
    pass
PYEOF
)
            if [[ "$_owner_check" == WRONG:* ]]; then
                echo "[svc] FAIL: agent $AGENT_ID is not the owner of service $name" >&2
                echo "[svc]   allocated agents: ${_owner_check#WRONG:}" >&2
                echo "[svc]   your role: ${AGENT_ROLE:-unknown}" >&2
                echo "[svc] Do not start services owned by other agents." >&2
                echo "[svc] Use ask_peer(<owner_agent_id>, '请启动 $name 服务')" >&2
                return 1
            fi
        fi
    fi

    # Clear leftover processes on this port (rogue child processes
    # from previous runs that supervisord doesn't know about).
    if [ -n "$port" ] && [ "$port" != "-" ]; then
        fuser -k "${port}/tcp" 2>/dev/null
        sleep 0.3
    fi

    # v105 T1 (was v102 P3.10): REJECT commands without explicit
    # port reference.  agents must pass --port / -p / $MY_SERVICE_PORT
    # or $port explicitly.  WARN was insufficient — Supervisor
    # observed agents ignore warnings (v97 R4 / v98 R5 / v101 R3
    # all had Supervisor reporting port drift and agent not reacting).
    if ! echo "$cmd" | grep -qE '(\$port|\$MY_SERVICE_PORT|--port|-p[[:space:]])'; then
        echo "[svc] FAIL: command refuses to start — no explicit port argument" >&2
        echo "[svc]   command: $cmd" >&2
        echo "[svc]   service: $name (services.json port $port)" >&2
        echo "[svc]   required: add --port \$MY_SERVICE_PORT or -p \$MY_SERVICE_PORT" >&2
        echo "[svc]   framework defaults (3000/5173/8080) drift from consensus and cause port-drift failures" >&2
        return 1
    fi

    cat > "/tmp/supervisor/conf.d/${name}.conf" <<CONF
[program:${name}]
command=${cmd}
directory=${cwd}
autostart=false
autorestart=true
startretries=3
startsecs=3
stopasgroup=true
killasgroup=true
stdout_logfile=/tmp/supervisor/${name}-stdout.log
stderr_logfile=/tmp/supervisor/${name}-stderr.log
stdout_logfile_maxbytes=5MB
stdout_logfile_backups=2
stderr_logfile_maxbytes=5MB
stderr_logfile_backups=2
environment=PORT="${port}",MY_SERVICE_PORT="${port}"
CONF

    supervisorctl -c /tmp/supervisor/supervisord.conf reread \
        >/dev/null 2>&1
    supervisorctl -c /tmp/supervisor/supervisord.conf update \
        >/dev/null 2>&1
    supervisorctl -c /tmp/supervisor/supervisord.conf restart \
        "$name" 2>&1 | tail -3
}

svc-stop() {
    _svc_ensure_supervisord || return 1
    supervisorctl -c /tmp/supervisor/supervisord.conf stop "$1"
}

svc-restart() {
    _svc_ensure_supervisord || return 1
    supervisorctl -c /tmp/supervisor/supervisord.conf restart "$1"
}

svc-status() {
    _svc_ensure_supervisord || return 1
    if [ -n "$1" ]; then
        supervisorctl -c /tmp/supervisor/supervisord.conf status "$1"
    else
        supervisorctl -c /tmp/supervisor/supervisord.conf status
    fi
}

svc-logs() {
    _svc_ensure_supervisord || return 1
    local name="$1" stream="${2:-stderr}" n="${3:-50}"
    if [ -z "$name" ]; then
        echo "Usage: svc-logs <name> [stderr|stdout] [lines]" >&2
        return 1
    fi
    tail -n "$n" "/tmp/supervisor/${name}-${stream}.log" \
        2>/dev/null || echo "No ${stream} log for ${name}"
}

# ─── Legacy helpers (prefer svc-* for new code) ─────────────

stop-port() {
    local port=$1
    local pids=$(ss -tlnp "sport = :$port" 2>/dev/null \
        | grep -oP 'pid=\K[0-9]+' | sort -u)
    if [ -z "$pids" ]; then
        fuser -k "$port/tcp" 2>/dev/null && return 0
        return 0
    fi
    for p in $pids; do
        kill -9 "$p" 2>/dev/null && echo "Killed PID $p on port $port"
    done
    sleep 1
}

start-bg() {
    local logfile="/tmp/svc-$(basename $1).log"
    local pidfile="/tmp/svc-$(basename $1).pid"
    if [ -f "$pidfile" ]; then
        kill -9 "$(cat $pidfile)" 2>/dev/null
        rm -f "$pidfile"
        sleep 1
    fi
    stdbuf -oL -eL nohup "$@" > "$logfile" 2>&1 &
    local pid=$!
    echo "$pid" > "$pidfile"
    sleep 2
    if kill -0 $pid 2>/dev/null; then
        echo "Started PID $pid, log: $logfile"
    else
        echo "FAILED to start, check: $logfile"
        tail -20 "$logfile"
        rm -f "$pidfile"
    fi
}

# ─── /usr/local/bin/svc-* wrappers (non-interactive reach) ─────
# Claude Code's Bash tool runs as `bash -c`, which does NOT read
# .bashrc. Functions defined above are thus unreachable from the
# agent's tool calls — agents observed falling back to `nohup npm
# run dev` after `svc-start: command not found`, which bypasses
# supervisord tracking and triggers endless port-supervisor ESC
# loops.  Wrappers in /usr/local/bin source this file on each
# call and forward to the function.
#
# Callers:
#   - orchestrator start.sh (after bashrc append)
#   - agent_server._hooks.install_svc_wrappers (sidecar startup)
# Both are bundle-hot-update paths — image-pinned start.sh cannot
# do this because bash PID 1 doesn't re-read after bundle apply.
_install_svc_wrappers() {
    local src="${BASH_SOURCE[0]:-$0}"
    src=$(readlink -f "$src" 2>/dev/null || echo "$src")
    local _sudo=""
    if [ ! -w /usr/local/bin ]; then
        if command -v sudo >/dev/null 2>&1; then
            _sudo="sudo"
        else
            echo "[svc] /usr/local/bin not writable and sudo unavailable" >&2
            return 1
        fi
    fi
    for _fn in svc-start svc-stop svc-restart svc-status svc-logs; do
        local _target="/usr/local/bin/$_fn"
        local _body="#!/bin/bash
source \"$src\"
$_fn \"\$@\""
        if [ -f "$_target" ] && [ "$(cat "$_target" 2>/dev/null)" = "$_body" ]; then
            continue
        fi
        echo "$_body" | $_sudo tee "$_target" >/dev/null 2>&1 \
            && $_sudo chmod +x "$_target" 2>/dev/null \
            || { echo "[svc] install $_fn failed" >&2; return 1; }
    done
    echo "[svc] wrappers ready at /usr/local/bin/svc-* (source=$src)"
}

_install_superpowers() {
    # Install superpowers plugin into the cache path Claude CLI auto-
    # discovers (~/.claude/plugins/cache/<marketplace>/<plugin>/<ver>).
    # Idempotent: skips if plugin.json already present at the target.
    local src="/opt/agent/skills/superpowers"
    local dst="/home/node/.claude/plugins/cache/claude-plugins-official/superpowers/5.0.7"
    if [ ! -d "$src" ]; then
        echo "[superpowers] source missing at $src — skip" >&2
        return 0
    fi
    if [ -f "$dst/.claude-plugin/plugin.json" ]; then
        echo "[superpowers] already installed at $dst — skip" >&2
        return 0
    fi
    sudo mkdir -p "$(dirname "$dst")" 2>/dev/null || mkdir -p "$(dirname "$dst")" 2>/dev/null
    if sudo cp -r "$src" "$dst" 2>/dev/null || cp -r "$src" "$dst" 2>/dev/null; then
        sudo chown -R node:node /home/node/.claude/plugins/ 2>/dev/null || true
        echo "[superpowers] plugin installed at $dst"
        return 0
    fi
    echo "[superpowers] install failed (cp returned non-zero)" >&2
    return 1
}

# CLI entry: `bash bashrc-extra.sh --install-wrappers` → install svc-*
# wrappers + superpowers plugin. Sourced usage (>> .bashrc or
# `source bashrc-extra.sh`) → just define functions, do nothing extra.
if [ "${BASH_SOURCE[0]:-}" = "${0:-}" ] && [ "${1:-}" = "--install-wrappers" ]; then
    _install_svc_wrappers
    rc=$?
    _install_superpowers
    sp_rc=$?
    [ $rc -eq 0 ] && [ $sp_rc -eq 0 ]
    exit $?
fi
