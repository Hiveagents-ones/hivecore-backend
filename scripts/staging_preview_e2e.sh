#!/usr/bin/env bash
# Staging E2E for unified_skill_pipeline (P-G.5 Stage 3).
# Triggers wizard mode + ECI mode end-to-end and verifies preview_html_url.
set -euo pipefail

SSH=${SSH:-aliyun-staging}
APPDIR=/opt/hivecore-backend

# Run a Python script file on staging with Django configured.
run_script() {
  local script_path="$1"
  ssh "$SSH" "sudo -u www-data bash -c 'cd $APPDIR && set -a && source .env && set +a && /opt/miniconda3/envs/venv-uv/bin/python $script_path'"
}

# Upload a heredoc as a script to staging temp path
upload_script() {
  # Usage: upload_script /tmp/target.py <<'EOF'
  #   python code
  # EOF
  local dest="$1"
  ssh "$SSH" "sudo tee $dest > /dev/null"
}

PYHEAD='import sys, os; sys.path.insert(0, "/opt/hivecore-backend"); os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings")'

echo "=== E2E 1/2: wizard mode (mode=create) ==="

upload_script /tmp/e2e_wiz_create.py <<PYEOF
$PYHEAD
import django
django.setup()
from execution.models import SkillCreatorSession
from tenants.models import Tenant
from django.contrib.auth import get_user_model
from orchestration.tasks import unified_skill_pipeline

User = get_user_model()
user, _ = User.objects.get_or_create(username='e2e-test', defaults={'password': 'x'})
tenant, _ = Tenant.objects.get_or_create(name='e2e-test')
sess = SkillCreatorSession.objects.create(
    user=user, tenant=tenant,
    draft_skill_md_body=(
        '---\n'
        'name: e2e-test-skill\n'
        'description: Use when E2E testing the preview pipeline.\n'
        '---\n'
        '# E2E test skill\n'
        'This skill exists only to verify the unified pipeline end-to-end.\n'
    ),
    draft_metadata={'name': 'e2e-test-skill'},
)
ar = unified_skill_pipeline.apply_async(kwargs={
    'mode': 'create',
    'session_id': str(sess.id),
    'tenant_id': str(tenant.id),
    'reason': 'staging E2E',
    'centrifugo_channel': f'wizard-preview:{sess.id}',
})
print(f'TASK_ID={ar.id}')
print(f'SESSION_ID={sess.id}')
PYEOF

TASK_INFO=$(run_script /tmp/e2e_wiz_create.py)
echo "$TASK_INFO"
WIZ_TASK=$(echo "$TASK_INFO" | grep -oE 'TASK_ID=[^ ]+' | cut -d= -f2)
echo "Wizard task enqueued: $WIZ_TASK"

echo "=== Poll wizard task until done (up to 10 min) ==="
for i in $(seq 1 60); do
  upload_script /tmp/e2e_poll.py <<PYEOF
$PYHEAD
import django; django.setup()
from celery.result import AsyncResult
from orchestration.tasks import unified_skill_pipeline
print(AsyncResult('$WIZ_TASK', app=unified_skill_pipeline.app).status)
PYEOF
  STATUS=$(run_script /tmp/e2e_poll.py)
  echo "  [${i}/60] status=$STATUS"
  if [ "$STATUS" = "SUCCESS" ] || [ "$STATUS" = "FAILURE" ]; then break; fi
  sleep 10
done

echo "=== Verify wizard session preview_html_url ==="
upload_script /tmp/e2e_wiz_verify.py <<PYEOF
$PYHEAD
import django
django.setup()
from execution.models import SkillCreatorSession
sess = SkillCreatorSession.objects.filter(user__username='e2e-test').order_by('-created_at').first()
print(f'preview_html_url_set={bool(sess.preview_html_url)}')
print(f'preview_html_url_head={(sess.preview_html_url or "(empty)")[:100]}')
print(f'benchmark_pass_rate={(sess.benchmark or {}).get("pass_rate", None)}')
print(f'eval_log_stages={[e["stage"] for e in (sess.eval_log or [])]}')
PYEOF
run_script /tmp/e2e_wiz_verify.py

echo
echo "=== E2E 2/2: ECI mode (mode=evaluate — direct Python dispatch) ==="
upload_script /tmp/e2e_eci_create.py <<PYEOF
$PYHEAD
import django
django.setup()
from execution.models import SkillRelease
from orchestration.tasks import unified_skill_pipeline

rel = SkillRelease.objects.filter(name='django-orm-basics', is_current=True).order_by('-created_at').first()
if rel is None:
    print('ECI_TASK=SKIP:no-current-release')
else:
    ar = unified_skill_pipeline.apply_async(kwargs={
        'mode': 'evaluate',
        'skill_release_id': str(rel.id),
        'tenant_id': str(rel.created_by_tenant_id or ''),
        'reason': 'staging E2E ECI mode',
        'centrifugo_channel': None,
        'reuse_feedback': False,
    })
    print(f'ECI_TASK={ar.id}')
PYEOF

ECI_INFO=$(run_script /tmp/e2e_eci_create.py)
echo "ECI enqueue result: $ECI_INFO"
ECI_TASK=$(echo "$ECI_INFO" | grep -oE 'ECI_TASK=[^ ]+' | cut -d= -f2)
echo "ECI task: $ECI_TASK"

if [ -n "$ECI_TASK" ] && [[ "$ECI_TASK" != SKIP:* ]]; then
  for i in $(seq 1 60); do
    upload_script /tmp/e2e_poll.py <<PYEOF
$PYHEAD
import django; django.setup()
from celery.result import AsyncResult
from orchestration.tasks import unified_skill_pipeline
print(AsyncResult('$ECI_TASK', app=unified_skill_pipeline.app).status)
PYEOF
    STATUS=$(run_script /tmp/e2e_poll.py)
    echo "  [${i}/60] status=$STATUS"
    if [ "$STATUS" = "SUCCESS" ] || [ "$STATUS" = "FAILURE" ]; then break; fi
    sleep 10
  done

  echo "=== Verify SkillRelease preview_html_url ==="
  upload_script /tmp/e2e_eci_verify.py <<PYEOF
$PYHEAD
import django
django.setup()
from execution.models import SkillRelease
rel = SkillRelease.objects.filter(name='django-orm-basics', is_current=True).first()
print(f'preview_html_url_set={bool(rel.preview_html_url)}')
print(f'preview_html_url_head={(rel.preview_html_url or "(empty)")[:100]}')
print(f'tier={rel.tier} pass_rate={(rel.benchmark or {}).get("pass_rate", None)}')
PYEOF
  run_script /tmp/e2e_eci_verify.py
fi

echo
echo "=== Done ==="
