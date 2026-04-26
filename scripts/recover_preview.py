#!/usr/bin/env python3
"""Recover an expired PreviewSession by creating a new ECI container.

Usage (on server):
    cd /opt/hivecore-backend
    /opt/miniconda3/envs/venv-uv/bin/python manage.py shell < scripts/recover_preview.py
"""
import asyncio
import json
import logging
import os
import time

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("recover_preview")

# ---- Configuration ----
EXECUTION_ROUND_ID = "d61f88f3-f2ee-40f3-86b1-bc9d048c3d71"
PREVIEW_SESSION_ID = "4002daff-5a73-484e-81ae-c62a2711f65e"
OSS_PREFIX = "deliveries/37c5d25f-6eb6-423f-a9b6-ba195d683c38/335/d61f88f3-f2ee-40f3-86b1-bc9d048c3d71/"
TENANT_ID = "37c5d25f-6eb6-423f-a9b6-ba195d683c38"
PROJECT_ID = "335"


def create_eci_container():
    """Create a lightweight ECI container to serve the project."""
    from alibabacloud_eci20180808.client import Client
    from alibabacloud_eci20180808.models import (
        CreateContainerGroupRequest,
        CreateContainerGroupRequestContainer,
        CreateContainerGroupRequestContainerPort as ContainerPort,
        CreateContainerGroupRequestContainerEnvironmentVar as EnvVar,
        CreateContainerGroupRequestTag as Tag,
    )
    from alibabacloud_tea_openapi.models import Config

    region = os.getenv("ECI_REGION", "cn-hangzhou")
    config = Config(
        access_key_id=os.getenv("ALIBABA_CLOUD_ACCESS_KEY_ID", ""),
        access_key_secret=os.getenv("ALIBABA_CLOUD_ACCESS_KEY_SECRET", ""),
        region_id=region,
    )
    client = Client(config)

    vswitch_ids = [
        s for s in os.getenv("ECI_VSWITCH_IDS", "").split(",") if s
    ]
    security_group_id = os.getenv("ECI_SECURITY_GROUP_ID", "")

    # Startup script using Python oss2 to download files (no unzip needed)
    startup_script = f"""#!/bin/bash

echo "=== Starting recovery ==="

# Step 1: Download artifacts from OSS using Python
echo "=== Downloading artifacts from OSS ==="
python3 << 'PYEOF'
import os, sys
try:
    import oss2
except ImportError:
    os.system("pip install oss2 -i https://mirrors.aliyun.com/pypi/simple/ -q")
    import oss2

ak_id = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_ID", "")
ak_secret = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_SECRET", "")
auth = oss2.Auth(ak_id, ak_secret)
bucket = oss2.Bucket(auth, "https://oss-cn-hangzhou.aliyuncs.com", "pro-hive")

prefix = "{OSS_PREFIX}"
base_dir = "/workspace/delivery"
skip_patterns = ["node_modules/", ".git/", ".acceptance_evidence/"]
downloaded = 0
skipped = 0

for obj in oss2.ObjectIterator(bucket, prefix=prefix):
    rel_path = obj.key[len(prefix):]
    if not rel_path or obj.key.endswith("/"):
        continue
    if any(p in rel_path for p in skip_patterns):
        skipped += 1
        continue

    local_path = os.path.join(base_dir, rel_path)
    os.makedirs(os.path.dirname(local_path), exist_ok=True)
    bucket.get_object_to_file(obj.key, local_path)
    downloaded += 1
    if downloaded % 50 == 0:
        print(f"  Downloaded {{downloaded}} files...")

print(f"Done: {{downloaded}} downloaded, {{skipped}} skipped")
PYEOF

echo "=== Artifacts downloaded ==="
ls -la /workspace/delivery/

# Step 2: Setup backend
echo "=== Setting up backend ==="
cd /workspace/delivery/backend
pip install --break-system-packages -r requirements.txt -i https://mirrors.aliyun.com/pypi/simple/ 2>&1 | tail -5
python3 seed.py 2>/dev/null || true

# Step 3: Setup frontend
echo "=== Setting up frontend ==="
cd /workspace/delivery/frontend

# Check if Node.js is available
if ! command -v node &>/dev/null; then
    echo "Installing Node.js..."
    curl -fsSL https://npmmirror.com/mirrors/node/v20.11.0/node-v20.11.0-linux-x64.tar.xz | tar -xJ -C /usr/local --strip-components=1
fi

npm config set registry https://registry.npmmirror.com
npm install --legacy-peer-deps 2>&1 | tail -10

# Skip vue-tsc type checking, just run vite build directly
npx vite build 2>&1 | tail -10

# Step 4: Start services
echo "=== Starting services ==="

# Backend: FastAPI on port 8081
cd /workspace/delivery/backend
echo "=== Trying to start backend ==="
python3 -c "from main import app; print('FastAPI app imported OK')" 2>&1
uvicorn main:app --host 0.0.0.0 --port 8081 &
BACKEND_PID=$!
sleep 2
if kill -0 $BACKEND_PID 2>/dev/null; then
    echo "Backend started on port 8081 (PID: $BACKEND_PID)"
else
    echo "ERROR: Backend failed to start, check logs above"
fi

# Frontend: serve built files on port 8080
cd /workspace/delivery/frontend
if [ -d "dist" ]; then
    cd dist
    nohup python3 -m http.server 8080 --bind 0.0.0.0 > /tmp/frontend.log 2>&1 &
else
    nohup python3 -m http.server 8080 --bind 0.0.0.0 > /tmp/frontend.log 2>&1 &
fi
echo "Frontend started on port 8080"

echo "=== All services started ==="
echo "Backend: http://0.0.0.0:8081"
echo "Frontend: http://0.0.0.0:8080"

# Keep container alive
while true; do sleep 3600; done
"""

    env_vars = [
        EnvVar(key="ALIBABA_CLOUD_ACCESS_KEY_ID", value=os.getenv("ALIBABA_CLOUD_ACCESS_KEY_ID", "")),
        EnvVar(key="ALIBABA_CLOUD_ACCESS_KEY_SECRET", value=os.getenv("ALIBABA_CLOUD_ACCESS_KEY_SECRET", "")),
    ]

    # Use orchestrator image (has Python + Node + tools)
    # ECI_ORCHESTRATOR_IMAGE contains full URL like:
    # hivecore-registry-vpc.cn-hangzhou.cr.aliyuncs.com/hivecore/orchestrator:latest
    image = os.getenv(
        "ECI_ORCHESTRATOR_IMAGE",
        "hivecore-registry-vpc.cn-hangzhou.cr.aliyuncs.com/hivecore/orchestrator:latest",
    )
    logger.info(f"Using image: {image}")

    container = CreateContainerGroupRequestContainer(
        name="preview-recovery",
        image=image,
        image_pull_policy="IfNotPresent",
        port=[
            ContainerPort(port=8080, protocol="TCP"),
            ContainerPort(port=8081, protocol="TCP"),
        ],
        environment_var=env_vars,
        cpu=2.0,
        memory=4.0,
        command=["/bin/bash", "-c", startup_script],
    )

    group_name = f"preview-recover-{PROJECT_ID}"

    request = CreateContainerGroupRequest(
        region_id=region,
        container_group_name=group_name,
        container=[container],
        security_group_id=security_group_id,
        v_switch_id=vswitch_ids[0] if vswitch_ids else "",
        auto_create_eip=True,
        eip_bandwidth=5,
        tag=[
            Tag(key="purpose", value="preview-recovery"),
            Tag(key="project_id", value=str(PROJECT_ID)),
            Tag(key="tenant_id", value=TENANT_ID),
        ],
        restart_policy="Never",
    )

    logger.info(f"Creating ECI container: {group_name}")
    response = client.create_container_group(request)
    container_group_id = response.body.container_group_id
    logger.info(f"ECI container created: {container_group_id}")
    return client, container_group_id, region


def wait_for_eip(client, container_group_id, region, timeout=180):
    """Wait for ECI container to get a public IP."""
    from alibabacloud_eci20180808.models import DescribeContainerGroupsRequest

    start = time.time()
    while time.time() - start < timeout:
        request = DescribeContainerGroupsRequest(
            region_id=region,
            container_group_ids=json.dumps([container_group_id]),
        )
        desc = client.describe_container_groups(request)
        groups = desc.body.container_groups or []
        if groups:
            group = groups[0]
            status = group.status
            internet_ip = getattr(group, "internet_ip", "")
            intranet_ip = getattr(group, "intranet_ip", "")
            logger.info(
                f"ECI status: {status}, internet_ip: {internet_ip}, "
                f"intranet_ip: {intranet_ip}"
            )
            if status == "Running" and internet_ip:
                return internet_ip
            elif status in ("Failed", "Expired", "Succeeded"):
                events = getattr(group, "events", []) or []
                reason = events[-1].message if events else "unknown"
                raise RuntimeError(
                    f"ECI container failed: {status}, reason: {reason}"
                )
        time.sleep(10)
    raise TimeoutError(f"ECI container did not get EIP within {timeout}s")


def update_preview_session(container_ip, exposed_port=8080):
    """Update PreviewSession with new container info."""
    from django.utils import timezone
    from datetime import timedelta
    from execution.models import PreviewSession, ExecutionRound

    session = PreviewSession.objects.get(id=PREVIEW_SESSION_ID)
    er = ExecutionRound.objects.get(id=EXECUTION_ROUND_ID)

    # Update session
    session.container_ip = container_ip
    session.exposed_port = exposed_port
    session.status = "running"
    session.started_at = timezone.now()
    session.expires_at = timezone.now() + timedelta(hours=72)  # 3 days
    session.build_logs += (
        f"\n[Recovery] Container recovered at {timezone.now()}\n"
        f"[Recovery] New IP: {container_ip}:{exposed_port}\n"
    )
    session.save()

    logger.info(
        f"PreviewSession updated: http://{container_ip}:{exposed_port}/"
    )
    return session


def main():
    """Run the full recovery flow."""
    logger.info("=" * 60)
    logger.info("Starting preview recovery")
    logger.info(f"  Execution Round: {EXECUTION_ROUND_ID}")
    logger.info(f"  Preview Session: {PREVIEW_SESSION_ID}")
    logger.info("=" * 60)

    # Step 1: Create ECI container
    client, container_group_id, region = create_eci_container()

    # Step 2: Wait for public IP
    logger.info("Waiting for container to start and get public IP...")
    eip = wait_for_eip(client, container_group_id, region)
    logger.info(f"Container public IP: {eip}")

    # Step 3: Update PreviewSession and ExecutionRound
    session = update_preview_session(eip, 8080)

    # Also update ecs_context
    from execution.models import ExecutionRound
    er = ExecutionRound.objects.get(id=EXECUTION_ROUND_ID)
    er.ecs_context = {
        "task_arn": container_group_id,
        "container_group_id": container_group_id,
        "architecture": "preview-recovery",
    }
    er.save(update_fields=["ecs_context", "updated_at"])

    logger.info("=" * 60)
    logger.info("Recovery complete!")
    logger.info(f"  Preview URL: http://{eip}:8080/")
    logger.info(f"  Backend API: http://{eip}:8081/")
    logger.info(f"  Container ID: {container_group_id}")
    logger.info("=" * 60)


main()
