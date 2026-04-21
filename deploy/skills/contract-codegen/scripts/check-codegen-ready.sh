#!/bin/bash
# v116-2a: verify codegen'd files are newer than api_spec

set -e
SPEC=${SPEC:-/workspace/shared/contracts/api_spec.yaml}
GEN_DIR="${1:-/workspace/frontend/src/generated}"

if [ ! -f "$SPEC" ]; then
    echo "WARN: spec $SPEC does not exist (skipping)"
    exit 0
fi
if [ ! -d "$GEN_DIR" ]; then
    echo "ERROR: generated dir $GEN_DIR missing - run codegen first"
    exit 1
fi

# Cross-platform stat (Linux / BSD)
get_mtime() {
    stat -c %Y "$1" 2>/dev/null || stat -f %m "$1" 2>/dev/null
}

spec_mtime=$(get_mtime "$SPEC")
newest_gen=$(find "$GEN_DIR" -type f 2>/dev/null | while read -r f; do
    get_mtime "$f"
done | sort -n | tail -1)

if [ -z "$newest_gen" ] || [ "$spec_mtime" -gt "$newest_gen" ]; then
    echo "ERROR: spec newer than generated/ - regenerate required"
    exit 1
fi

echo "OK: generated/ fresh relative to spec"
exit 0
