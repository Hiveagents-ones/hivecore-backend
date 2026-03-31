#!/bin/bash
# Deploy orchestrator code bundle to OSS
# Usage: ./scripts/deploy_bundle.sh
#
# This script:
# 1. Copies latest orchestration code + skills into the bundle staging area
# 2. Packages as tar.gz
# 3. Uploads to OSS
# 4. Updates CODE_BUNDLE_URL in .env and celery-extra.env
#
# Run on the production server (<REDACTED_SERVER_IP>)

set -e

BACKEND_DIR="/opt/hivecore-backend"
BUNDLE_DIR="/tmp/bundle_rebuild"
HASH=$(cd "$BACKEND_DIR" && git rev-parse --short HEAD)

echo "=== Deploying bundle: orchestrator-${HASH} ==="

# Step 1: Update orchestrator code
echo "[1/4] Copying orchestrator code..."
cp "$BACKEND_DIR/orchestration/container_orchestrator.py" "$BUNDLE_DIR/orchestrator/orchestration/"
cp "$BACKEND_DIR/orchestration/_acceptance.py" "$BUNDLE_DIR/orchestrator/orchestration/"

# Step 2: Update skills
echo "[2/4] Copying skills..."
mkdir -p "$BUNDLE_DIR/orchestrator/skills"
cp "$BACKEND_DIR/skills/_index.md" "$BUNDLE_DIR/orchestrator/skills/"
# Copy all skill directories
for skill_dir in "$BACKEND_DIR/skills"/*/; do
    skill_name=$(basename "$skill_dir")
    if [ -f "$skill_dir/SKILL.md" ]; then
        mkdir -p "$BUNDLE_DIR/orchestrator/skills/$skill_name"
        cp -r "$skill_dir"/* "$BUNDLE_DIR/orchestrator/skills/$skill_name/"
        echo "  - $skill_name"
    fi
done

# Step 3: Package
echo "[3/4] Packaging..."
cd "$BUNDLE_DIR"
tar czf "/tmp/orchestrator-${HASH}.tar.gz" orchestrator/ packages/
echo "  Bundle: /tmp/orchestrator-${HASH}.tar.gz ($(du -h /tmp/orchestrator-${HASH}.tar.gz | cut -f1))"

# Step 4: Upload to OSS
echo "[4/4] Uploading to OSS..."
export $(grep -E '^ALIBABA' "$BACKEND_DIR/.env" | xargs)
/opt/miniconda3/envs/venv-uv/bin/python3 -c "
import oss2, os, sys
auth = oss2.Auth(os.environ['ALIBABA_CLOUD_ACCESS_KEY_ID'], os.environ['ALIBABA_CLOUD_ACCESS_KEY_SECRET'])
bucket = oss2.Bucket(auth, 'oss-cn-hangzhou.aliyuncs.com', 'pro-hive')
h = sys.argv[1]
bucket.put_object_from_file(f'code-bundles/orchestrator-{h}.tar.gz', f'/tmp/orchestrator-{h}.tar.gz')
print(f'  Uploaded: oss://pro-hive/code-bundles/orchestrator-{h}.tar.gz')
" "$HASH"

# Update env
NEW_URL="https://pro-hive.oss-cn-hangzhou-internal.aliyuncs.com/code-bundles/orchestrator-${HASH}.tar.gz"
sed -i "s|CODE_BUNDLE_URL=.*|CODE_BUNDLE_URL=${NEW_URL}|" "$BACKEND_DIR/.env" /etc/hivecore-celery-extra.env

echo ""
echo "=== Done: orchestrator-${HASH} ==="
echo "CODE_BUNDLE_URL=${NEW_URL}"
echo ""
echo "Remember to restart celery worker: systemctl restart hivecore-celery"
