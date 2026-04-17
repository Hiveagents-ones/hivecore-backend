#!/bin/bash
# list-protected.sh — List files that implement passed requirements.
#
# Strategy: for each hint in PASSED_HINTS, grep `best` ref for files
# containing it.  The union is the protected set.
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

PASSED_HINTS_CSV="${PASSED_HINTS:-}"
if [ -z "$PASSED_HINTS_CSV" ] && [ -f /workspace/shared/passed_hints.txt ]; then
    PASSED_HINTS_CSV=$(tr '\n' ',' < /workspace/shared/passed_hints.txt | sed 's/,$//')
fi
IFS=',' read -ra HINTS <<< "$PASSED_HINTS_CSV"

if [ -z "$PASSED_HINTS_CSV" ]; then
    echo "[list-protected] PASSED_HINTS not set — no hints available"
    echo "  (orchestrator should inject this env var)"
    exit 0
fi

for root in "${ROOTS[@]}"; do
    cd "$root"
    if ! git rev-parse best >/dev/null 2>&1; then
        cd - >/dev/null
        continue
    fi
    echo "=== $root (protected files in best) ==="
    PROTECTED=""
    for hint in "${HINTS[@]}"; do
        hint_trim=$(echo "$hint" | xargs)
        [ -z "$hint_trim" ] && continue
        while IFS= read -r line; do
            [ -z "$line" ] && continue
            f=$(echo "$line" | cut -d: -f2-)
            PROTECTED="$PROTECTED$f\n"
        done <<< "$(git grep -l "$hint_trim" best 2>/dev/null || true)"
    done
    if [ -n "$PROTECTED" ]; then
        printf "$PROTECTED" | sort -u | sed 's/^/  /'
    else
        echo "  (none matched by hints)"
    fi
    cd - >/dev/null
done
