#!/bin/bash
# Staging variant of push_code.sh:
#  - uploads bundle to oss://test-hives/code-bundles/  (NOT pro-hive)
#  - registers BundleRelease on aliyun-staging server  (NOT aliyun-hivecore)
#  - defaults to tier=beta, never promotes to production
#
# Use this for staging-side experimentation; never run against production.
set -euo pipefail
cd "$(dirname "$0")/../.."   # → backend/

TIER="beta"
PROMOTE="0"
REGISTER="1"
VERSION=""

while [ $# -gt 0 ]; do
    case "$1" in
        --tier)        TIER="$2"; shift 2 ;;
        --promote)     PROMOTE="1"; shift ;;
        --no-register) REGISTER="0"; shift ;;
        --*)           echo "Unknown option: $1" >&2; exit 2 ;;
        *)
            if [ -z "$VERSION" ]; then VERSION="$1"
            else echo "Unexpected positional arg: $1" >&2; exit 2
            fi
            shift ;;
    esac
done
VERSION="${VERSION:-vBeta-$(git rev-parse --short HEAD)}"
BUNDLE="orchestrator-${VERSION}.tar.gz"
TMP_DIR=$(mktemp -d)

# Staging-specific overrides
OSS_BUCKET="${STAGING_BUNDLE_BUCKET:-test-hives}"
OSS_ENDPOINT="${STAGING_OSS_ENDPOINT:-oss-cn-hangzhou.aliyuncs.com}"
SSH_HOST="${ALIYUN_SSH_HOST:-aliyun-staging}"
BACKEND_DIR="${HIVECORE_BACKEND_DIR:-/opt/hivecore-backend}"
PYTHON_BIN="${HIVECORE_PYTHON:-/opt/miniconda3/envs/venv-uv/bin/python}"

echo "=== Packaging staging code bundle: $BUNDLE ==="
echo "  target OSS:  oss://$OSS_BUCKET/code-bundles/$BUNDLE"
echo "  register on: $SSH_HOST"
echo "  tier:        $TIER  (promote=$PROMOTE)"

# ---- Identical packaging layout to push_code.sh ----
mkdir -p "$TMP_DIR/orchestrator/orchestration"
echo "" > "$TMP_DIR/orchestrator/orchestration/__init__.py"
for pyfile in orchestration/*.py; do
    [ "$(basename "$pyfile")" = "__init__.py" ] && continue
    [ "$(basename "$pyfile")" = "apps.py" ] && continue
    cp "$pyfile" "$TMP_DIR/orchestrator/orchestration/"
done
for subpkg in search_providers agent_templates composer; do
    if [ -d "orchestration/$subpkg" ]; then
        cp -r "orchestration/$subpkg" "$TMP_DIR/orchestrator/orchestration/"
    fi
done

mkdir -p "$TMP_DIR/packages"
cp -r src/hivecore_core "$TMP_DIR/packages/"
cp -r src/agentscope    "$TMP_DIR/packages/"

AGENT_SRC=""
if [ -n "${PUSH_AGENT_SRC:-}" ] && [ -d "$PUSH_AGENT_SRC/agent_server" ]; then
    AGENT_SRC="$PUSH_AGENT_SRC"
elif [ -d deploy/agent/agent_server ]; then AGENT_SRC="deploy/agent"
elif [ -d "../deploy/agent/agent_server" ]; then AGENT_SRC="../deploy/agent"
fi
if [ -n "$AGENT_SRC" ]; then
    mkdir -p "$TMP_DIR/agent"
    cp -r "$AGENT_SRC/agent_server"  "$TMP_DIR/agent/"
    cp -r "$AGENT_SRC/peer_comm"     "$TMP_DIR/agent/"
    cp -r "$AGENT_SRC/mcp_manager"   "$TMP_DIR/agent/"
    cp -r "$AGENT_SRC/reflection"    "$TMP_DIR/agent/"
    cp    "$AGENT_SRC/claude_runner.py" "$TMP_DIR/agent/"
    [ -f "$AGENT_SRC/a2a_serve.py" ] && cp "$AGENT_SRC/a2a_serve.py" "$TMP_DIR/agent/"
    [ -f "$AGENT_SRC/start.sh" ] && cp "$AGENT_SRC/start.sh" "$TMP_DIR/agent/" && \
        chmod +x "$TMP_DIR/agent/start.sh"
    [ -d "$AGENT_SRC/hooks" ]    && cp -r "$AGENT_SRC/hooks"    "$TMP_DIR/agent/"
    [ -d "$AGENT_SRC/skills" ]   && cp -r "$AGENT_SRC/skills"   "$TMP_DIR/agent/"
    [ -d "$AGENT_SRC/commands" ] && cp -r "$AGENT_SRC/commands" "$TMP_DIR/agent/"
fi

if [ -d deploy/skills ]; then
    cp -r deploy/skills "$TMP_DIR/skills"
fi

# Use the same start.sh content as push_code.sh produces (we don't
# duplicate it here; just reference deploy/orchestrator/start.sh).
mkdir -p "$TMP_DIR/orchestrator/agent-config/hooks"
AGENT_CFG_SRC=""
for cand in \
    "../deploy/orchestrator/agent-config" \
    "deploy/orchestrator/agent-config"
do
    if [ -d "$cand" ]; then AGENT_CFG_SRC="$cand"; break; fi
done
if [ -z "$AGENT_CFG_SRC" ]; then
    echo "ERROR: no agent-config source found" >&2; exit 1
fi
echo "Using agent-config from: $AGENT_CFG_SRC"

cp "$AGENT_CFG_SRC/CLAUDE.md"          "$TMP_DIR/orchestrator/agent-config/"
cp "$AGENT_CFG_SRC/bashrc-extra.sh"    "$TMP_DIR/orchestrator/agent-config/"
mkdir -p "$TMP_DIR/agent/hooks"
for hk in "$AGENT_CFG_SRC"/hooks/*.sh; do
    [ -f "$hk" ] || continue
    cp "$hk" "$TMP_DIR/orchestrator/agent-config/hooks/"
    cp "$hk" "$TMP_DIR/agent/hooks/"
    chmod +x "$TMP_DIR/agent/hooks/$(basename "$hk")"
done

# Copy start.sh verbatim from existing prod source so behavior is identical
for s in "../deploy/orchestrator/start.sh" "deploy/orchestrator/start.sh"; do
    if [ -f "$s" ]; then
        cp "$s" "$TMP_DIR/orchestrator/start.sh"
        chmod +x "$TMP_DIR/orchestrator/start.sh"
        break
    fi
done

chmod -R a+rX "$TMP_DIR"

DIRS_TO_TAR="orchestrator"
[ -d "$TMP_DIR/packages" ] && DIRS_TO_TAR="$DIRS_TO_TAR packages"
[ -d "$TMP_DIR/agent" ]    && DIRS_TO_TAR="$DIRS_TO_TAR agent"
[ -d "$TMP_DIR/skills" ]   && DIRS_TO_TAR="$DIRS_TO_TAR skills"
tar czf "/tmp/$BUNDLE" -C "$TMP_DIR" $DIRS_TO_TAR
rm -rf "$TMP_DIR"

SIZE=$(ls -lh "/tmp/$BUNDLE" | awk '{print $5}')
echo "Bundle: /tmp/$BUNDLE ($SIZE)"

echo "Uploading to staging OSS..."
aliyun oss cp "/tmp/$BUNDLE" "oss://$OSS_BUCKET/code-bundles/$BUNDLE" \
    --endpoint "$OSS_ENDPOINT" --force 2>&1 | tail -2

# Internal endpoint so ECI containers can read without egress traffic
INTERNAL_URL="https://$OSS_BUCKET.oss-cn-hangzhou-internal.aliyuncs.com/code-bundles/$BUNDLE"
echo ""
echo "=== Uploaded ==="
echo "Bundle URL (internal): $INTERNAL_URL"

if [ "$REGISTER" = "1" ]; then
    echo ""
    echo "=== Registering BundleRelease on $SSH_HOST ==="
    echo "  version=$VERSION  tier=$TIER  promote=$PROMOTE"

    REG_OK=0
    ssh "$SSH_HOST" "cd $BACKEND_DIR && $PYTHON_BIN manage.py shell" <<PYEOF && REG_OK=1
from execution.models import BundleRelease
release, created = BundleRelease.objects.update_or_create(
    version="$VERSION",
    defaults={
        "url": "$INTERNAL_URL",
        "tier": "$TIER",
        "description": "Auto-registered by push_code_staging.sh",
    },
)
print(("created " if created else "updated ") + repr(release))
if "$PROMOTE" == "1":
    release.promote("$TIER")
    print("promoted: now is_current=True within tier=$TIER")
PYEOF

    if [ "$REG_OK" = "0" ]; then
        echo "WARNING: DB registration failed; bundle URL above can be registered manually."
    fi
fi

rm -f "/tmp/$BUNDLE"
echo ""
echo "=== Done ==="
echo "Pin a round to this bundle:"
echo "  er.bundle_version = '$VERSION'"
