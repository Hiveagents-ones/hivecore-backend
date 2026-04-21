# ── v116-1a: npm cache cleanup at agent startup ───────────────
# v114 post-mortem: /home/node/.npm/_cacache grew to 540MB in 3h
# Clean on every bash session start to prevent long-running disk bloat.
if command -v npm >/dev/null 2>&1; then
    npm cache clean --force 2>/dev/null || true
fi
rm -rf /home/node/.npm/_cacache 2>/dev/null || true

# ── fuser shim (container has no psmisc) ──────────────────────
# Agents default to `fuser -k PORT/tcp` from training data.
# Without this shim the kill silently fails → port drift loops.
if ! command -v fuser &>/dev/null; then
    sudo tee /usr/local/bin/fuser > /dev/null << 'FUSEREOF'
#!/bin/bash
KILL=false
while [[ "$1" == -* ]]; do [[ "$1" == *k* ]] && KILL=true; shift; done
PORT="${1%%/*}"
[ -z "$PORT" ] && { echo "Usage: fuser [-k] PORT/tcp" >&2; exit 1; }
PIDS=$(ss -tlnp "sport = :$PORT" 2>/dev/null | grep -oP 'pid=\K[0-9]+' | sort -u)
[ -z "$PIDS" ] && exit 1
echo "$1: $PIDS"
$KILL && for p in $PIDS; do kill -9 "$p" 2>/dev/null; done && sleep 1
exit 0
FUSEREOF
    sudo chmod +x /usr/local/bin/fuser
fi

# Service management helpers for background processes.
# Works without fuser/lsof (not installed in slim containers).

# Kill whatever is listening on a port. Usage: stop-port 8000
stop-port() {
    local port=$1
    # Find PIDs via /proc/net/tcp (works without lsof/fuser)
    local pids=$(ss -tlnp "sport = :$port" 2>/dev/null \
        | grep -oP 'pid=\K[0-9]+' | sort -u)
    if [ -z "$pids" ]; then
        # Fallback: try fuser if available
        fuser -k "$port/tcp" 2>/dev/null && return 0
        return 0
    fi
    for p in $pids; do
        kill -9 "$p" 2>/dev/null && echo "Killed PID $p on port $port"
    done
    sleep 1
}

# Start a background service. Usage: start-bg node dist/server.js
# Saves PID to /tmp/svc-{name}.pid for reliable stop later.
start-bg() {
    local logfile="/tmp/svc-$(basename $1).log"
    local pidfile="/tmp/svc-$(basename $1).pid"
    # Kill previous instance if PID file exists
    if [ -f "$pidfile" ]; then
        kill -9 "$(cat $pidfile)" 2>/dev/null
        rm -f "$pidfile"
        sleep 1
    fi
    nohup "$@" > "$logfile" 2>&1 &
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
