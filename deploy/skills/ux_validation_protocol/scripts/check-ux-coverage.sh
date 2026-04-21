#!/bin/bash
# v113-A: UX validation coverage checker.
# Usage: bash check-ux-coverage.sh [transcript_path]
set -euo pipefail

TRANSCRIPT="${1:-${CLAUDE_RUNNER_TRANSCRIPT:-/workspace/_logs/ux-validation.jsonl}}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

python3 "$SCRIPT_DIR/parse-transcript.py" \
    --transcript "$TRANSCRIPT" \
    --min-clicks 5 \
    --min-network 3 \
    --min-fill 3
