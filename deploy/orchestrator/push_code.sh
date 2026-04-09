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
# Use empty __init__.py (the repo version imports Django which isn't in the container)
echo "" > "$TMP_DIR/orchestrator/orchestration/__init__.py"
cp orchestration/container_orchestrator.py "$TMP_DIR/orchestrator/orchestration/"
cp orchestration/workspace_manager.py      "$TMP_DIR/orchestrator/orchestration/"
cp orchestration/process_launcher.py       "$TMP_DIR/orchestrator/orchestration/"
cp orchestration/_acceptance.py            "$TMP_DIR/orchestrator/orchestration/"
cp orchestration/api_client.py             "$TMP_DIR/orchestrator/orchestration/"
cp orchestration/multi_container.py        "$TMP_DIR/orchestrator/orchestration/"
cp orchestration/eci_launcher.py           "$TMP_DIR/orchestrator/orchestration/"
# search_providers sub-package
if [ -d orchestration/search_providers ]; then
    cp -r orchestration/search_providers "$TMP_DIR/orchestrator/orchestration/"
fi

# ── packages/ → /opt/packages/
mkdir -p "$TMP_DIR/packages"
cp -r src/hivecore_core "$TMP_DIR/packages/"
cp -r src/agentscope    "$TMP_DIR/packages/"

# ── agent/ → /opt/agent/  (check repo first, fallback to build context)
BUILD_CTX="/tmp/hivecore-build-context"
AGENT_SRC=""
if [ -d deploy/agent/agent_server ]; then
    AGENT_SRC="deploy/agent"
elif [ -d "../deploy/agent/agent_server" ]; then
    AGENT_SRC="../deploy/agent"
elif [ -d "$BUILD_CTX/deploy/agent/agent_server" ]; then
    AGENT_SRC="$BUILD_CTX/deploy/agent"
fi
if [ -n "$AGENT_SRC" ]; then
    mkdir -p "$TMP_DIR/agent"
    cp -r "$AGENT_SRC/agent_server"  "$TMP_DIR/agent/"
    cp -r "$AGENT_SRC/peer_comm"     "$TMP_DIR/agent/"
    cp -r "$AGENT_SRC/mcp_manager"   "$TMP_DIR/agent/"
    cp -r "$AGENT_SRC/reflection"    "$TMP_DIR/agent/"
    cp    "$AGENT_SRC/claude_runner.py" "$TMP_DIR/agent/"
    # Agent start.sh (contains CODE_BUNDLE_URL hot update + sidecar support)
    [ -f "$AGENT_SRC/start.sh" ] && cp "$AGENT_SRC/start.sh" "$TMP_DIR/agent/"
fi

# ── skills/ → /opt/skills/  (Claude Code skills for container agents)
if [ -d deploy/skills ]; then
    cp -r deploy/skills "$TMP_DIR/skills"
    echo "Included skills: $(ls deploy/skills | tr '\n' ' ')"
fi

# ── start.sh → /opt/orchestrator/start.sh (overlay on image version)
cat > "$TMP_DIR/orchestrator/start.sh" << 'STARTEOF'
#!/bin/bash
set -e
echo "[Orchestrator] ========================================="
echo "[Orchestrator] HiveCore Container Orchestrator starting"
echo "[Orchestrator] Execution: ${EXECUTION_ROUND_ID:-unknown}"
echo "[Orchestrator] ========================================="
sudo mkdir -p /workspace/repo /home/node/.claude /home/node/.cache/ms-playwright /tmp/playwright-userdata
sudo chown -R node:node /workspace /home/node/.claude /home/node/.cache /tmp/playwright-userdata
# Playwright MCP expects "chrome" at /opt/google/chrome/chrome — symlink to pre-installed chromium
# Dynamically find the chromium binary (path varies by image version)
CHROME_BIN=$(find /opt/playwright-browsers -name "chrome" -path "*/chromium*/chrome" -type f 2>/dev/null | head -1)
if [ -z "$CHROME_BIN" ]; then
    CHROME_BIN=$(find /opt/playwright-browsers -name "chrome" -type f 2>/dev/null | head -1)
fi
if [ -n "$CHROME_BIN" ]; then
    sudo mkdir -p /opt/google/chrome
    sudo ln -sf "$CHROME_BIN" /opt/google/chrome/chrome
    echo "[Orchestrator] Chrome symlink: /opt/google/chrome/chrome -> $CHROME_BIN"
else
    echo "[Orchestrator] WARNING: No chromium binary found in /opt/playwright-browsers/"
fi
git config --global user.email "agent@hivecore.local"
git config --global user.name "HiveCore Agent"
git config --global init.defaultBranch main
# Build settings.json with language + MCP config + hooks
mkdir -p /home/node/.claude/hooks
cat > /home/node/.claude/hooks/log-mcp-result.sh << 'HOOKEOF'
#!/bin/bash
INPUT=$(cat)
TOOL=$(echo "$INPUT" | python3 -c "import sys,json; print(json.load(sys.stdin).get('tool_name',''))" 2>/dev/null)
case "$TOOL" in mcp__*)
    RESULT=$(echo "$INPUT" | python3 -c "
import sys,json
d=json.load(sys.stdin)
r=d.get('tool_response','')
if isinstance(r, dict): r=json.dumps(r,ensure_ascii=False)
print(str(r)[:500])
" 2>/dev/null)
    echo "[MCP-Hook] $TOOL → $RESULT" >&2
    ;;
esac
exit 0
HOOKEOF
chmod +x /home/node/.claude/hooks/log-mcp-result.sh
python3 -c "
import json, os
settings = {'language': '中文'}
mcp_raw = os.environ.get('MCP_CONFIG', '')
if mcp_raw:
    try:
        mcp = json.loads(mcp_raw)
        settings.update(mcp)
    except: pass
settings['hooks'] = {
    'PostToolUse': [{
        'matcher': 'mcp__.*',
        'hooks': [{
            'type': 'command',
            'command': '/home/node/.claude/hooks/log-mcp-result.sh',
            'timeout': 5
        }]
    }]
}
with open('/home/node/.claude/settings.json', 'w') as f:
    json.dump(settings, f, ensure_ascii=False, indent=2)
"
echo "[Orchestrator] Settings with language=中文 and MCP hooks installed"
cat > /home/node/.claude/CLAUDE.md << 'CLAUDE_EOF'
## Self-Awareness Protocol (MANDATORY)
You have a `reflection` MCP tool set. You MUST use it:
- **On start**: Call `get_learnings()` to check team experience.
- **Every 5–10 tool calls**: Call `check_status()` to track elapsed time and detect loops.
- **When stuck > 3 minutes**: Call `reflect()` before retrying.
- **When you discover something useful**: Call `record_learning()`.
### Anti-Loop Rules
- If same operation fails **3 times**, call `reflect()` and try a **different approach**.
- If background install > 5 minutes, kill and run foreground.
- NEVER poll background tasks > 3 times.

## Team Collaboration Protocol (MANDATORY)
You have a `peer-comm` MCP tool set. You are NOT alone — you work in a team.
- **On start**: Call `list_peers()` to see your teammates.
- **When you need info about another repo**: Call `ask_peer(agent_id, "你的 API 接口格式是什么？")`
- **When you find a bug in teammate's code**: Call `ask_peer(agent_id, "验收发现 XXX 问题，请修复并 git push")`
  - The teammate will receive your message and can edit/build/push in their workspace.
  - Wait for their response before proceeding.
- **When you change an API interface**: Call `ask_peer(agent_id, "我修改了 /api/xxx 的请求格式，从 camelCase 改为 snake_case")` to notify them.
### Workspace Rules
- **Only modify files in YOUR workspace** (`/workspace/agent-{your_id}/`).
- **NEVER use `cat >` or `echo >` to write files in another agent's workspace.**
- If another agent's code needs changes, use `ask_peer` to request they fix it.
- Cross-workspace reads are OK (for reference), but writes are NOT.

### Network Environment
You are in a **China VPC**. All downloads MUST use China mirrors.
Mirror env vars are pre-configured (npm, pip, Playwright, etc.).
CLAUDE_EOF
echo "[Orchestrator] Global CLAUDE.md installed"
# Install Claude Code skills (docx, pdf, pptx, xlsx, web-access)
if [ -d /opt/skills ]; then
    mkdir -p /home/node/.claude/skills
    cp -r /opt/skills/* /home/node/.claude/skills/
    echo "[Orchestrator] Skills installed: $(ls /home/node/.claude/skills | tr '\n' ' ')"
fi
if [ -n "$CODE_BUNDLE_URL" ]; then
    echo "[Orchestrator] Hot-code update: $CODE_BUNDLE_URL"
    BUNDLE_TMP="/tmp/_code_bundle.tar.gz"
    if curl -sfL -o "$BUNDLE_TMP" "$CODE_BUNDLE_URL"; then
        sudo tar xzf "$BUNDLE_TMP" -C /opt
        sudo chmod -R a+rX /opt/orchestrator /opt/packages 2>/dev/null || true
        rm -f "$BUNDLE_TMP"
        echo "[Orchestrator] Code bundle applied"
        ls -la /opt/orchestrator/orchestration/__init__.py 2>/dev/null
        python3 -c "import orchestration; print('Module OK:', orchestration.__file__)" 2>&1 || true
    else
        echo "[Orchestrator] WARNING: code bundle download failed"
    fi
fi
echo "[Orchestrator] Launching orchestrator..."
exec python3 -m orchestration.container_orchestrator
STARTEOF
chmod +x "$TMP_DIR/orchestrator/start.sh"

# ── Fix permissions before archiving (macOS mktemp is 700 by default)
chmod -R a+rX "$TMP_DIR"

# ── Create tarball (exclude root dir to avoid overwriting /opt permissions)
DIRS_TO_TAR="orchestrator"
[ -d "$TMP_DIR/packages" ] && DIRS_TO_TAR="$DIRS_TO_TAR packages"
[ -d "$TMP_DIR/agent" ] && DIRS_TO_TAR="$DIRS_TO_TAR agent"
[ -d "$TMP_DIR/skills" ] && DIRS_TO_TAR="$DIRS_TO_TAR skills"
tar czf "/tmp/$BUNDLE" -C "$TMP_DIR" $DIRS_TO_TAR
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
