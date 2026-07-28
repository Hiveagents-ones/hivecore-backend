#!/bin/bash
# push_code.sh — Package orchestrator code, upload to OSS, register in
# the BundleRelease table on aliyun-hivecore.
#
# Usage:
#   ./deploy/orchestrator/push_code.sh [version] [--tier beta|production|experimental] [--promote] [--no-register]
#
# The version defaults to the current git short hash.
# Default tier: beta (safe — does not affect production rounds).
# --promote marks the new release is_current=True within its tier
#   (atomically demotes any existing current row in that tier).
# --no-register skips the SSH → Django step (local / offline builds).
#
# After a successful push, the script prints a ready-to-run fire-round
# snippet that pins the test round to this bundle via
# ExecutionRound.bundle_version. No systemd restart required.
#
# Env overrides:
#   PUSH_AGENT_SRC       — path to agent/ source (worktree override)
#   ALIYUN_SSH_HOST      — ssh host for DB registration (default: aliyun-hivecore)
#   HIVECORE_BACKEND_DIR — remote path to the backend repo
#                          (default: /opt/hivecore-backend)
#   HIVECORE_PYTHON      — remote interpreter
#                          (default: /opt/miniconda3/envs/venv-uv/bin/python)

set -euo pipefail
cd "$(dirname "$0")/../.."   # → backend/

TIER="beta"
PROMOTE="0"
REGISTER="1"
VERSION=""

while [ $# -gt 0 ]; do
    case "$1" in
        --tier)
            TIER="$2"; shift 2 ;;
        --promote)
            PROMOTE="1"; shift ;;
        --no-register)
            REGISTER="0"; shift ;;
        --*)
            echo "Unknown option: $1" >&2; exit 2 ;;
        *)
            if [ -z "$VERSION" ]; then
                VERSION="$1"
            else
                echo "Unexpected positional arg: $1" >&2; exit 2
            fi
            shift ;;
    esac
done
VERSION="${VERSION:-$(git rev-parse --short HEAD)}"
BUNDLE="orchestrator-${VERSION}.tar.gz"
TMP_DIR=$(mktemp -d)

echo "=== Packaging code bundle: $BUNDLE ==="

# ── orchestration/ → /opt/orchestrator/orchestration/
mkdir -p "$TMP_DIR/orchestrator/orchestration"
# Use empty __init__.py (the repo version imports Django which isn't in the container)
echo "" > "$TMP_DIR/orchestrator/orchestration/__init__.py"
# Copy ALL .py files (not a fixed list — avoids missing new modules)
for pyfile in orchestration/*.py; do
    [ "$(basename "$pyfile")" = "__init__.py" ] && continue
    [ "$(basename "$pyfile")" = "apps.py" ] && continue
    cp "$pyfile" "$TMP_DIR/orchestrator/orchestration/"
done
# Sub-packages
for subpkg in search_providers agent_templates composer; do
    if [ -d "orchestration/$subpkg" ]; then
        cp -r "orchestration/$subpkg" "$TMP_DIR/orchestrator/orchestration/"
    fi
done

# ── packages/ → /opt/packages/
mkdir -p "$TMP_DIR/packages"
cp -r src/hivecore_core "$TMP_DIR/packages/"
cp -r src/agentscope    "$TMP_DIR/packages/"

# ── agent/ → /opt/agent/  (check repo first, fallback to build context)
BUILD_CTX="/tmp/hivecore-build-context"
AGENT_SRC=""
# v119: PUSH_AGENT_SRC env override wins — needed when building from a worktree
# whose ../deploy points at main branch but we want feat-branch agent files.
if [ -n "${PUSH_AGENT_SRC:-}" ] && [ -d "$PUSH_AGENT_SRC/agent_server" ]; then
    AGENT_SRC="$PUSH_AGENT_SRC"
elif [ -d "../hive_runtime/agent/agent_server" ]; then
    AGENT_SRC="../hive_runtime/agent"
elif [ -d "../deploy/agent/agent_server" ]; then
    AGENT_SRC="../deploy/agent"
elif [ -d deploy/agent/agent_server ]; then
    AGENT_SRC="deploy/agent"
elif [ -d "$BUILD_CTX/deploy/agent/agent_server" ]; then
    AGENT_SRC="$BUILD_CTX/deploy/agent"
fi
if [ -n "$AGENT_SRC" ]; then
    mkdir -p "$TMP_DIR/agent"
    cp -r "$AGENT_SRC/agent_server"  "$TMP_DIR/agent/"
    cp -r "$AGENT_SRC/peer_comm"     "$TMP_DIR/agent/"
    cp -r "$AGENT_SRC/mcp_manager"   "$TMP_DIR/agent/"
    cp -r "$AGENT_SRC/reflection"    "$TMP_DIR/agent/"
    # user-gate MCP server (P3) — silent skip on older deploy repos
    [ -d "$AGENT_SRC/user_gate" ] && cp -r "$AGENT_SRC/user_gate" "$TMP_DIR/agent/"
    cp    "$AGENT_SRC/claude_runner.py" "$TMP_DIR/agent/"
    [ -f "$AGENT_SRC/a2a_serve.py" ] && cp "$AGENT_SRC/a2a_serve.py" "$TMP_DIR/agent/"
    # Agent start.sh (contains CODE_BUNDLE_URL hot update + sidecar support)
    # Force +x even if source repo dropped the bit (multi_container.py inline-
    # bootstrap exec's this file directly, so a 644 mode → "Permission denied"
    # crash-loops the sidecar).
    [ -f "$AGENT_SRC/start.sh" ] && cp "$AGENT_SRC/start.sh" "$TMP_DIR/agent/" && \
        chmod +x "$TMP_DIR/agent/start.sh"
    # peer-comm push (v119): hooks + /verify skill + slash commands
    # (silent skip if absent so older deploy repos still build).
    [ -d "$AGENT_SRC/hooks" ]    && cp -r "$AGENT_SRC/hooks"    "$TMP_DIR/agent/"
    [ -d "$AGENT_SRC/skills" ]   && cp -r "$AGENT_SRC/skills"   "$TMP_DIR/agent/"
    [ -d "$AGENT_SRC/commands" ] && cp -r "$AGENT_SRC/commands" "$TMP_DIR/agent/"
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
# ── Install agent config from bundle files ──────────────────
# All hot-updatable config lives in /opt/orchestrator/agent-config/
# so code bundles can ship CLAUDE.md, hooks, .bashrc changes.
_AGENT_CFG="/opt/orchestrator/agent-config"
if [ -f "$_AGENT_CFG/CLAUDE.md" ]; then
    mkdir -p /home/node/.claude
    cp "$_AGENT_CFG/CLAUDE.md" /home/node/.claude/CLAUDE.md
    echo "[Orchestrator] CLAUDE.md installed from bundle"
else
    echo "[Orchestrator] WARNING: $_AGENT_CFG/CLAUDE.md not found"
fi
if [ -f "$_AGENT_CFG/bashrc-extra.sh" ]; then
    cat "$_AGENT_CFG/bashrc-extra.sh" >> /home/node/.bashrc
    echo "[Orchestrator] .bashrc extras installed from bundle"
    # v119.11 — generate /usr/local/bin/svc-* wrappers.  bash -c (Claude
    # Code Bash tool) does not read .bashrc, so the functions alone are
    # unreachable.  Wrappers forward to the sourced functions.
    bash "$_AGENT_CFG/bashrc-extra.sh" --install-wrappers || \
        echo "[Orchestrator] svc-* wrapper install warned (non-fatal)"
fi
if [ -d "$_AGENT_CFG/hooks" ]; then
    mkdir -p /home/node/.claude/hooks
    cp "$_AGENT_CFG/hooks/"* /home/node/.claude/hooks/
    chmod +x /home/node/.claude/hooks/*.sh 2>/dev/null
    echo "[Orchestrator] Hooks installed from bundle"
fi
# Build settings.json with language + MCP config + hooks
python3 -c "
import json, os
settings = {'language': '中文'}
mcp_raw = os.environ.get('MCP_CONFIG', '')
if mcp_raw:
    try:
        mcp = json.loads(mcp_raw)
        settings.update(mcp)
    except: pass
hooks_dir = '/home/node/.claude/hooks'
hook_files = [f for f in os.listdir(hooks_dir) if f.endswith('.sh')] if os.path.isdir(hooks_dir) else []
if hook_files:
    settings['hooks'] = {
        'PostToolUse': [{
            'matcher': 'mcp__.*',
            'hooks': [{
                'type': 'command',
                'command': os.path.join(hooks_dir, hook_files[0]),
                'timeout': 5
            }]
        }]
    }
with open('/home/node/.claude/settings.json', 'w') as f:
    json.dump(settings, f, ensure_ascii=False, indent=2)
"
echo "[Orchestrator] Settings installed"
# Install Claude Code skills (docx, pdf, pptx, xlsx, web-access)
if [ -d /opt/skills ]; then
    mkdir -p /home/node/.claude/skills
    cp -r /opt/skills/* /home/node/.claude/skills/
    echo "[Orchestrator] Skills installed: $(ls /home/node/.claude/skills | tr '\n' ' ')"
fi
# svc-start / svc-stop / etc. are defined as shell functions in
# bashrc-extra.sh (sourced into /home/node/.bashrc above). No $PATH
# symlinks here — they'd shadow the supervisord-backed function.
# See memory/feedback_dockerfile_extra.md for rationale.
if [ -n "$CODE_BUNDLE_URL" ]; then
    echo "[Orchestrator] Hot-code update: $CODE_BUNDLE_URL"
    BUNDLE_TMP="/tmp/_code_bundle.tar.gz"
    if curl -sfL -o "$BUNDLE_TMP" "$CODE_BUNDLE_URL"; then
        sudo tar xzf "$BUNDLE_TMP" -C /opt
        sudo chmod -R a+rX /opt/orchestrator /opt/packages 2>/dev/null || true
        rm -f "$BUNDLE_TMP"
        echo "[Orchestrator] Code bundle applied"
        python3 -c "import orchestration; print('Module OK:', orchestration.__file__)" 2>&1 || true
        # Re-install agent config from updated bundle
        if [ -f "$_AGENT_CFG/CLAUDE.md" ]; then
            cp "$_AGENT_CFG/CLAUDE.md" /home/node/.claude/CLAUDE.md
            echo "[Orchestrator] CLAUDE.md re-applied from bundle"
        fi
        if [ -f "$_AGENT_CFG/bashrc-extra.sh" ]; then
            cat "$_AGENT_CFG/bashrc-extra.sh" >> /home/node/.bashrc
            bash "$_AGENT_CFG/bashrc-extra.sh" --install-wrappers || true
        fi
        # Re-install skills from updated bundle
        if [ -d /opt/skills ]; then
            mkdir -p /home/node/.claude/skills
            cp -r /opt/skills/* /home/node/.claude/skills/
            echo "[Orchestrator] Skills re-applied from bundle: $(ls /home/node/.claude/skills | tr '\n' ' ')"
        fi
        if [ -d "$_AGENT_CFG/hooks" ]; then
            cp "$_AGENT_CFG/hooks/"* /home/node/.claude/hooks/ 2>/dev/null
            chmod +x /home/node/.claude/hooks/*.sh 2>/dev/null
        fi
    else
        echo "[Orchestrator] WARNING: code bundle download failed"
    fi
fi
# v116-1a: npm cache cleanup at orchestrator startup
# v114 post-mortem: /home/node/.npm/_cacache grew to 540MB in 3h
if command -v npm >/dev/null 2>&1; then
    npm cache clean --force 2>/dev/null || true
fi
rm -rf /home/node/.npm/_cacache 2>/dev/null || true
echo "[Orchestrator] Launching orchestrator..."
exec python3 -m orchestration.container_orchestrator
STARTEOF
chmod +x "$TMP_DIR/orchestrator/start.sh"

# ── agent-config/: hot-updatable agent environment files ─────
# These files are installed by start.sh into the agent home dir.
# Shipping them as standalone files (not heredocs in start.sh)
# means code bundles can update CLAUDE.md, hooks, bashrc without
# rebuilding the container image.
#
# Source-of-truth is the deploy repo (../deploy/orchestrator/agent-config).
# The backend repo's older copy was a bundling mis-sync hazard — v106
# onwards we read the live deploy repo directly.
mkdir -p "$TMP_DIR/orchestrator/agent-config/hooks"

AGENT_CFG_SRC=""
for cand in \
    "../hive_runtime/orchestrator/agent-config" \
    "../deploy/orchestrator/agent-config" \
    "deploy/orchestrator/agent-config"
do
    if [ -d "$cand" ]; then
        AGENT_CFG_SRC="$cand"
        break
    fi
done
if [ -z "$AGENT_CFG_SRC" ]; then
    echo "ERROR: no agent-config source found" >&2
    exit 1
fi
echo "Using agent-config from: $AGENT_CFG_SRC"

cp "$AGENT_CFG_SRC/CLAUDE.md" \
   "$TMP_DIR/orchestrator/agent-config/CLAUDE.md"
cp "$AGENT_CFG_SRC/bashrc-extra.sh" \
   "$TMP_DIR/orchestrator/agent-config/bashrc-extra.sh"
# Copy every *.sh under hooks/ to BOTH:
#   - $TMP_DIR/orchestrator/agent-config/hooks/ → /opt/orchestrator/agent-config/hooks/
#       (used by _hooks.py:install_agent_hooks to copy into ~/.claude/hooks)
#   - $TMP_DIR/agent/hooks/                    → /opt/agent/hooks/
#       (where workspace_manager.py registers PreToolUse hooks via
#        settings.local.json command paths). Without this second copy
#        service-guard / contract-check-gate / plan-gate / etc. never
#        fire — Claude Code silently skips a missing hook command.
mkdir -p "$TMP_DIR/agent/hooks"
for hk in "$AGENT_CFG_SRC"/hooks/*.sh; do
    [ -f "$hk" ] || continue
    cp "$hk" "$TMP_DIR/orchestrator/agent-config/hooks/"
    cp "$hk" "$TMP_DIR/agent/hooks/"
    chmod +x "$TMP_DIR/agent/hooks/$(basename "$hk")"
done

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
# Bucket is overridable via BUNDLE_OSS_BUCKET; defaults to the prod bundle bucket.
BUNDLE_OSS_BUCKET="${BUNDLE_OSS_BUCKET:-pro-hive}"
BUNDLE_OSS_ENDPOINT_PUBLIC="${BUNDLE_OSS_ENDPOINT_PUBLIC:-oss-cn-hangzhou.aliyuncs.com}"
BUNDLE_OSS_ENDPOINT_INTERNAL="${BUNDLE_OSS_ENDPOINT_INTERNAL:-oss-cn-hangzhou-internal.aliyuncs.com}"
echo "Uploading to OSS bucket: $BUNDLE_OSS_BUCKET ..."
aliyun oss cp "/tmp/$BUNDLE" "oss://${BUNDLE_OSS_BUCKET}/code-bundles/$BUNDLE" \
    --endpoint "$BUNDLE_OSS_ENDPOINT_PUBLIC" --force 2>&1 | tail -2

# ── Generate internal URL for ECI
INTERNAL_URL="https://${BUNDLE_OSS_BUCKET}.${BUNDLE_OSS_ENDPOINT_INTERNAL}/code-bundles/$BUNDLE"
echo ""
echo "=== Done ==="
echo "Bundle URL (internal): $INTERNAL_URL"

# ── Register in DB (BundleRelease table on aliyun-hivecore) ───
SSH_HOST="${ALIYUN_SSH_HOST:-aliyun-hivecore}"
BACKEND_DIR="${HIVECORE_BACKEND_DIR:-/opt/hivecore-backend}"
PYTHON_BIN="${HIVECORE_PYTHON:-/opt/miniconda3/envs/venv-uv/bin/python}"

if [ "$REGISTER" = "1" ]; then
    echo ""
    echo "=== Registering BundleRelease on $SSH_HOST ==="
    echo "  version=$VERSION  tier=$TIER  promote=$PROMOTE"

    # Pipe a Python script via stdin to manage.py shell (handles
    # indentation and multi-line constructs cleanly, unlike -c).
    REG_OK=0
    ssh "$SSH_HOST" "cd $BACKEND_DIR && $PYTHON_BIN manage.py shell" <<PYEOF && REG_OK=1
from execution.models import BundleRelease
release, created = BundleRelease.objects.update_or_create(
    version="$VERSION",
    defaults={
        "url": "$INTERNAL_URL",
        "tier": "$TIER",
        "description": "Auto-registered by push_code.sh",
    },
)
print(("created " if created else "updated ") + repr(release))
promote = "$PROMOTE" == "1"
if promote:
    release.promote("$TIER")
    print("promoted: now is_current=True within tier=$TIER")
else:
    print("not promoted (is_current=" + str(release.is_current) + ")")
PYEOF

    if [ "$REG_OK" = "0" ]; then
        echo "WARNING: DB registration failed — bundle is uploaded but not"
        echo "in the BundleRelease table. Register manually:"
        echo "  ssh $SSH_HOST 'cd $BACKEND_DIR && $PYTHON_BIN manage.py shell'"
        echo "  >>> from execution.models import BundleRelease"
        echo "  >>> BundleRelease.objects.create(version='$VERSION',"
        echo "  ...                               url='$INTERNAL_URL',"
        echo "  ...                               tier='$TIER')"
    fi
else
    echo ""
    echo "(--no-register: skipping DB registration)"
fi

echo ""
echo "=== Fire-and-forget test round (pin this bundle) ==="
cat <<EOF
  ssh $SSH_HOST "cd $BACKEND_DIR && $PYTHON_BIN manage.py shell -c '
from api.models import Project
from execution.models import ExecutionRound, ExecutionProgress
from orchestration.tasks import execute_project_a2a
p = Project.objects.get(id=<project_id>)  # e.g. 335
last = ExecutionRound.objects.filter(project=p).order_by(\"-round_number\").first()
er = ExecutionRound.objects.create(
    tenant=p.tenant, project=p,
    round_number=(last.round_number + 1) if last else 1,
    requirement_text=(p.description or \"\")[:2000],
    options={\"max_rounds\":2, \"parallel\":True, \"pr_mode\":False, \"skip_validation\":False, \"edit_mode\":False},
    status=\"pending\",
    bundle_version=\"$VERSION\",   # ← DB pin, no systemd restart needed
)
ExecutionProgress.objects.create(execution_round=er, current_phase=\"queued\", total_requirements=1)
print(\"ROUND_ID=\" + str(er.id) + \" TASK=\" + execute_project_a2a.apply_async(args=[str(er.id)]).id)
'"
EOF

if [ "$PROMOTE" = "1" ] && [ "$TIER" = "production" ]; then
    echo ""
    echo "⚠️  This bundle is now the PRODUCTION default (is_current=True)."
    echo "   All new rounds without an explicit bundle_version pin will"
    echo "   use it at their next launch. Running rounds are unaffected."
fi

rm -f "/tmp/$BUNDLE"
