#!/bin/bash
# push_code.sh — Package orchestrator code and upload to OSS.
#
# Usage:
#   ./deploy/orchestrator/push_code.sh [version]
#
# The version defaults to the current git short hash.
# After upload, set CODE_BUNDLE_URL in the backend .env to enable
# hot-code updates for new ECI containers:
#
#   CODE_BUNDLE_URL=https://pro-hive.oss-cn-hangzhou-internal.aliyuncs.com/code-bundles/orchestrator-<version>.tar.gz
#
# This replaces the full image rebuild flow for pure-code changes.

set -euo pipefail
cd "$(dirname "$0")/../.."   # → backend/

VERSION="${1:-$(git rev-parse --short HEAD)}"
BUNDLE="orchestrator-${VERSION}.tar.gz"
TMP_DIR=$(mktemp -d)

echo "=== Packaging code bundle: $BUNDLE ==="

# ── orchestration/ → /opt/orchestrator/orchestration/
mkdir -p "$TMP_DIR/orchestrator/orchestration"
cp orchestration/__init__.py        "$TMP_DIR/orchestrator/orchestration/" 2>/dev/null || echo "" > "$TMP_DIR/orchestrator/orchestration/__init__.py"
cp orchestration/container_orchestrator.py "$TMP_DIR/orchestrator/orchestration/"
cp orchestration/workspace_manager.py      "$TMP_DIR/orchestrator/orchestration/"
cp orchestration/process_launcher.py       "$TMP_DIR/orchestrator/orchestration/"
cp orchestration/_acceptance.py            "$TMP_DIR/orchestrator/orchestration/"
cp orchestration/api_client.py             "$TMP_DIR/orchestrator/orchestration/"

# ── packages/ → /opt/packages/
mkdir -p "$TMP_DIR/packages"
cp -r src/hivecore_core "$TMP_DIR/packages/"
cp -r src/agentscope    "$TMP_DIR/packages/"

# ── agent/ → /opt/agent/  (agent_server, peer_comm, etc.)
mkdir -p "$TMP_DIR/agent"
if [ -d deploy/agent/agent_server ]; then
    cp -r deploy/agent/agent_server  "$TMP_DIR/agent/"
    cp -r deploy/agent/peer_comm     "$TMP_DIR/agent/"
    cp -r deploy/agent/mcp_manager   "$TMP_DIR/agent/"
    cp -r deploy/agent/reflection    "$TMP_DIR/agent/"
    cp    deploy/agent/claude_runner.py "$TMP_DIR/agent/"
fi

# ── start.sh → /opt/orchestrator/start.sh
cp deploy/orchestrator/start.sh "$TMP_DIR/orchestrator/start.sh"

# ── Create tarball
tar czf "/tmp/$BUNDLE" -C "$TMP_DIR" .
rm -rf "$TMP_DIR"

SIZE=$(ls -lh "/tmp/$BUNDLE" | awk '{print $5}')
echo "Bundle: /tmp/$BUNDLE ($SIZE)"

# ── Upload to OSS
echo "Uploading to OSS..."
aliyun oss cp "/tmp/$BUNDLE" "oss://pro-hive/code-bundles/$BUNDLE" \
    --endpoint oss-cn-hangzhou.aliyuncs.com --force 2>&1 | tail -2

# ── Generate internal URL for ECI
INTERNAL_URL="https://pro-hive.oss-cn-hangzhou-internal.aliyuncs.com/code-bundles/$BUNDLE"
echo ""
echo "=== Done ==="
echo "Bundle URL (internal): $INTERNAL_URL"
echo ""
echo "To activate, set on the backend server:"
echo "  echo 'CODE_BUNDLE_URL=$INTERNAL_URL' >> /opt/hivecore-backend/.env"
echo "  sudo systemctl restart hivecore-celery"

rm -f "/tmp/$BUNDLE"
