#!/bin/bash
# auto-revert.sh — Restore protected files to `best` tag state.
#
# Scans all git repos in cwd, finds files changed since best that match
# PASSED_HINTS, and runs `git checkout best -- <file>` on them.
set -eu

ROOTS=()
if [ -d .git ]; then
    ROOTS+=(".")
fi
for d in */; do
    if [ -d "$d.git" ]; then
        ROOTS+=("${d%/}")
    fi
done

if [ ${#ROOTS[@]} -eq 0 ]; then
    echo "[auto-revert] No git repos found"
    exit 0
fi

PASSED_HINTS_CSV="${PASSED_HINTS:-}"
if [ -z "$PASSED_HINTS_CSV" ] && [ -f /workspace/shared/passed_hints.txt ]; then
    PASSED_HINTS_CSV=$(tr '\n' ',' < /workspace/shared/passed_hints.txt | sed 's/,$//')
fi
IFS=',' read -ra HINTS <<< "$PASSED_HINTS_CSV"

TOTAL_REVERTED=0

for root in "${ROOTS[@]}"; do
    cd "$root"
    if ! git rev-parse best >/dev/null 2>&1; then
        cd - >/dev/null
        continue
    fi

    CHANGED=$(git diff --name-only best..HEAD 2>/dev/null || true)
    [ -z "$CHANGED" ] && { cd - >/dev/null; continue; }

    REVERTED_IN_ROOT=0
    while IFS= read -r f; do
        [ -z "$f" ] && continue
        should_revert=0
        if [ -z "$PASSED_HINTS_CSV" ]; then
            # No hints — revert everything changed (aggressive fallback)
            should_revert=1
        else
            for hint in "${HINTS[@]}"; do
                hint_trim=$(echo "$hint" | xargs)
                [ -z "$hint_trim" ] && continue
                if git show "best:$f" 2>/dev/null | grep -qF "$hint_trim"; then
                    should_revert=1
                    break
                fi
            done
        fi
        if [ $should_revert -eq 1 ]; then
            if git checkout best -- "$f" 2>/dev/null; then
                echo "[auto-revert] $root: restored $f"
                REVERTED_IN_ROOT=$((REVERTED_IN_ROOT + 1))
            fi
        fi
    done <<< "$CHANGED"

    if [ $REVERTED_IN_ROOT -gt 0 ]; then
        echo "[auto-revert] $root: $REVERTED_IN_ROOT file(s) restored"
        TOTAL_REVERTED=$((TOTAL_REVERTED + REVERTED_IN_ROOT))
    fi
    cd - >/dev/null
done

echo "[auto-revert] total: $TOTAL_REVERTED file(s) restored from best"
