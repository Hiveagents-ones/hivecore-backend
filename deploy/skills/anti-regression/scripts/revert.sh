#!/bin/bash
# revert.sh <file> — Restore a single file to its state at `best` tag.
#
# Usage: bash revert.sh path/to/file
set -eu

if [ $# -lt 1 ]; then
    echo "Usage: $0 <file-path>" >&2
    exit 2
fi

FILE="$1"

ROOTS=()
if [ -d .git ]; then
    ROOTS+=(".")
fi
for d in */; do
    if [ -d "$d.git" ]; then
        ROOTS+=("${d%/}")
    fi
done

for root in "${ROOTS[@]}"; do
    cd "$root"
    if ! git rev-parse best >/dev/null 2>&1; then
        cd - >/dev/null
        continue
    fi
    # Check if file exists in best
    if git cat-file -e "best:$FILE" 2>/dev/null; then
        if git checkout best -- "$FILE" 2>/dev/null; then
            echo "[revert] $root: restored $FILE from best"
            cd - >/dev/null
            exit 0
        fi
    fi
    # Also try stripped path (agent may pass repo-relative)
    STRIPPED="${FILE#$root/}"
    if [ "$STRIPPED" != "$FILE" ] && git cat-file -e "best:$STRIPPED" 2>/dev/null; then
        if git checkout best -- "$STRIPPED" 2>/dev/null; then
            echo "[revert] $root: restored $STRIPPED from best"
            cd - >/dev/null
            exit 0
        fi
    fi
    cd - >/dev/null
done

echo "[revert] $FILE not found in any repo's best tag" >&2
exit 1
