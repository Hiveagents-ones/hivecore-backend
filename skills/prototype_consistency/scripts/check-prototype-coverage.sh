#!/bin/bash
# v113-E: check if plan subtasks cover prototype pages.
# Usage: bash check-prototype-coverage.sh <plan.json>
set -euo pipefail

PLAN_JSON="${1:-}"
PROTO_DIR="/workspace/shared/prototypes"
GAP_LOG="/workspace/shared/prototype-gap.log"

if [ -z "$PLAN_JSON" ] || [ ! -f "$PLAN_JSON" ]; then
    echo "[v113-E] usage: $0 <plan.json>" >&2
    exit 2
fi

if [ ! -d "$PROTO_DIR" ]; then
    echo "[v113-E] no prototypes/ dir — skip"
    exit 0
fi

# Extract page names from prototype *.md (Pages: <comma-separated>)
PAGES=$(grep -h '^Pages:' "$PROTO_DIR"/*.md 2>/dev/null | \
    sed 's/^Pages:[[:space:]]*//' | tr ',' '\n' | \
    sed 's/^[[:space:]]*//;s/[[:space:]]*$//' | sort -u | grep -v '^$' || true)

if [ -z "$PAGES" ]; then
    echo "[v113-E] prototypes have no Pages — skip"
    exit 0
fi

# Extract parent_prototypes refs from plan
COVERED=$(jq -r '
    .subtasks[]?
    | .parent_prototypes // []
    | .[]
' "$PLAN_JSON" 2>/dev/null | sort -u || true)

MISSING=""
while IFS= read -r page; do
    [ -z "$page" ] && continue
    if ! echo "$COVERED" | grep -qF "$page"; then
        MISSING="$MISSING$page\n"
    fi
done <<< "$PAGES"

if [ -n "$MISSING" ]; then
    echo -e "[v113-E] prototype pages NOT covered by plan:\n$MISSING" | \
        tee "$GAP_LOG" >&2
    # Do not block — just warn
    exit 0
fi

echo "[v113-E] prototype coverage OK"
exit 0
