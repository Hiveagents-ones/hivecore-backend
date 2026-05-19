#!/bin/bash
set -euo pipefail

# Copy backend source mounted at /opt/hivecore-backend
# Expected env vars: DATABASE_URL, REDIS_URL, SKILLS_CREATOR_LLM_*
cd /opt/hivecore-backend

# Start Celery worker on preview-build queue
exec celery -A backend worker \
    --queues=preview-build \
    --concurrency=2 \
    --loglevel=info \
    --time-limit=900 \
    --soft-time-limit=850 \
    --pool=threads
