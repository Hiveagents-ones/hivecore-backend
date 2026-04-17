#!/bin/bash
# check-diff.sh — Compare HEAD to best checkpoint, flag protected file changes.
#
# Exit codes:
#   0  clean (no protected files changed, or no `best` tag yet)
#   1  protected files changed — caller must revert before continuing
set -eu

FINAL="${1:-}"

# Find git roots (agent may have multiple repos)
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
    echo "[check-diff] No git repos found in $(pwd)"
    exit 0
fi

PASSED_HINTS_CSV="${PASSED_HINTS:-}"
if [ -z "$PASSED_HINTS_CSV" ] && [ -f /workspace/shared/passed_hints.txt ]; then
    PASSED_HINTS_CSV=$(tr '\n' ',' < /workspace/shared/passed_hints.txt | sed 's/,$//')
fi
IFS=',' read -ra HINTS <<< "$PASSED_HINTS_CSV"

TOTAL_FLAGGED=0

for root in "${ROOTS[@]}"; do
    cd "$root"
    if ! git rev-parse best >/dev/null 2>&1; then
        echo "[check-diff] $root: no 'best' tag yet (R1 or pre-checkpoint)"
        cd - >/dev/null
        continue
    fi

    CHANGED=$(git diff --name-only best..HEAD 2>/dev/null || true)
    if [ -z "$CHANGED" ]; then
        echo "[check-diff] $root: clean (0 files changed since best)"
        cd - >/dev/null
        continue
    fi

    N_CHANGED=$(echo "$CHANGED" | wc -l | tr -d ' ')
    echo "[check-diff] $root: $N_CHANGED file(s) differ from best"

    # Flag files that match passed hints
    FLAGGED=""
    if [ -n "$PASSED_HINTS_CSV" ] && [ ${#HINTS[@]} -gt 0 ]; then
        while IFS= read -r f; do
            [ -z "$f" ] && continue
            [ ! -f "$f" ] && continue
            for hint in "${HINTS[@]}"; do
                hint_trim=$(echo "$hint" | xargs)
                [ -z "$hint_trim" ] && continue
                if git show "best:$f" 2>/dev/null | grep -qF "$hint_trim"; then
                    FLAGGED="$FLAGGED$f\n"
                    break
                fi
            done
        done <<< "$CHANGED"
    fi

    if [ -n "$FLAGGED" ]; then
        N_FLAGGED=$(printf "$FLAGGED" | grep -c . || true)
        echo "[WARN] $root: $N_FLAGGED protected file(s) changed (passed-req code):"
        printf "$FLAGGED" | sed 's/^/  /'
        TOTAL_FLAGGED=$((TOTAL_FLAGGED + N_FLAGGED))
    fi
    cd - >/dev/null
done

if [ $TOTAL_FLAGGED -gt 0 ]; then
    echo ""
    echo "[WARN] $TOTAL_FLAGGED protected file(s) must be reverted."
    echo "       Run: bash \"\$CLAUDE_SKILL_DIR/scripts/auto-revert.sh\""
    if [ "$FINAL" = "--final" ]; then
        exit 1
    fi
    exit 1
fi

echo "[OK] no protected files changed"
exit 0
