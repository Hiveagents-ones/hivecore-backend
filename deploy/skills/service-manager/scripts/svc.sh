#!/bin/bash
# Service manager for background processes.
# Works in slim containers without fuser/lsof.
#
# Usage:
#   svc start <command...> --port <port>
#   svc stop <port>
#   svc restart <command...> --port <port>
#   svc status [port]
#   svc logs <port>

set -euo pipefail

PIDDIR="/tmp/svc-pids"
LOGDIR="/tmp/svc-logs"
mkdir -p "$PIDDIR" "$LOGDIR"

_find_pid_by_port() {
    local port=$1
    # Method 1: PID file
    if [ -f "$PIDDIR/$port.pid" ]; then
        local pid=$(cat "$PIDDIR/$port.pid")
        if kill -0 "$pid" 2>/dev/null; then
            echo "$pid"
            return
        fi
        rm -f "$PIDDIR/$port.pid"
    fi
    # Method 2: ss (works without lsof/fuser)
    ss -tlnp "sport = :$port" 2>/dev/null \
        | grep -oP 'pid=\K[0-9]+' | head -1
}

cmd_start() {
    local port=""
    local args=()
    # Parse --port from args
    while [ $# -gt 0 ]; do
        case "$1" in
            --port) port="$2"; shift 2 ;;
            *) args+=("$1"); shift ;;
        esac
    done
    if [ -z "$port" ]; then
        echo "ERROR: --port required"
        echo "Usage: svc start <command> --port <port>"
        exit 1
    fi
    # Kill existing process on this port
    cmd_stop "$port" 2>/dev/null || true
    # Start
    local logfile="$LOGDIR/$port.log"
    nohup "${args[@]}" > "$logfile" 2>&1 &
    local pid=$!
    echo "$pid" > "$PIDDIR/$port.pid"
    sleep 3
    if kill -0 "$pid" 2>/dev/null; then
        echo "OK: PID $pid on port $port"
        echo "Log: $logfile"
        # Verify port is actually listening
        if ss -tln "sport = :$port" 2>/dev/null | grep -q ":$port"; then
            echo "Port $port: LISTENING"
        else
            echo "WARNING: PID alive but port $port not listening yet"
            echo "Last 5 lines of log:"
            tail -5 "$logfile"
        fi
    else
        echo "FAILED: process died immediately"
        echo "Last 20 lines of log:"
        tail -20 "$logfile"
        rm -f "$PIDDIR/$port.pid"
        exit 1
    fi
}

cmd_stop() {
    local port=$1
    local pid=$(_find_pid_by_port "$port")
    if [ -n "$pid" ]; then
        kill -9 "$pid" 2>/dev/null && echo "Killed PID $pid on port $port"
        # Also kill child processes
        pkill -9 -P "$pid" 2>/dev/null || true
        rm -f "$PIDDIR/$port.pid"
        sleep 1
    else
        echo "No process found on port $port"
    fi
}

cmd_restart() {
    # Same args as start
    cmd_start "$@"
}

cmd_status() {
    local port="${1:-}"
    if [ -n "$port" ]; then
        local pid=$(_find_pid_by_port "$port")
        if [ -n "$pid" ]; then
            echo "Port $port: PID $pid (running)"
        else
            echo "Port $port: not running"
        fi
    else
        # Show all tracked services
        echo "Tracked services:"
        shopt -s nullglob
        for pidfile in "$PIDDIR"/*.pid; do
            [ -f "$pidfile" ] || continue
            local p=$(basename "$pidfile" .pid)
            local pid=$(cat "$pidfile")
            if kill -0 "$pid" 2>/dev/null; then
                echo "  Port $p: PID $pid (running)"
            else
                echo "  Port $p: PID $pid (dead)"
                rm -f "$pidfile"
            fi
        done
        # Also show any listening ports
        echo "Listening ports:"
        ss -tln 2>/dev/null | grep LISTEN | awk '{print "  "$4}'
    fi
}

cmd_logs() {
    local port=$1
    local logfile="$LOGDIR/$port.log"
    if [ -f "$logfile" ]; then
        tail -30 "$logfile"
    else
        echo "No log file for port $port"
    fi
}

case "${1:-help}" in
    start)   shift; cmd_start "$@" ;;
    stop)    shift; cmd_stop "$@" ;;
    restart) shift; cmd_restart "$@" ;;
    status)  shift; cmd_status "$@" ;;
    logs)    shift; cmd_logs "$@" ;;
    *)
        echo "Usage: svc <start|stop|restart|status|logs>"
        echo ""
        echo "  svc start node dist/server.js --port 8000"
        echo "  svc stop 8000"
        echo "  svc restart node dist/server.js --port 8000"
        echo "  svc status"
        echo "  svc logs 8000"
        ;;
esac
