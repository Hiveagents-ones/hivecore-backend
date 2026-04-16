# Auto-protect background processes from pipe death
start-bg() {
    nohup "$@" > "/tmp/svc-$(basename $1)-$$.log" 2>&1 &
    local pid=$!
    sleep 2
    if kill -0 $pid 2>/dev/null; then
        echo "Started PID $pid, log: /tmp/svc-$(basename $1)-$$.log"
    else
        echo "FAILED to start, check: /tmp/svc-$(basename $1)-$$.log"
        cat "/tmp/svc-$(basename $1)-$$.log" | tail -20
    fi
}
