#!/usr/bin/env bash
# Staging E2E for Persona-as-Subagent (P-G aspect 装配阶段 2).
# Triggers a round on a known staging project with TeamMember.persona
# set, then watches the ECI sidecar log for the persona-loaded line.

set -euo pipefail

SSH=${SSH:-aliyun-staging}
PROJECT_ID=${PROJECT_ID:-662}
PERSONA_ID=${PERSONA_ID:-pragmatic-shipper}

echo "=== [1/5] Setup: set TeamMember.persona on project $PROJECT_ID ==="
ssh "$SSH" "cd /opt/hivecore-backend && sudo -u www-data /opt/miniconda3/envs/venv-uv/bin/python -c \"
import django, os
os.environ.setdefault('DJANGO_SETTINGS_MODULE','backend.settings')
django.setup()
from api.models import Project, TeamMember
try:
    p = Project.objects.get(id=${PROJECT_ID})
except Project.DoesNotExist:
    print('NO_PROJECT — id=${PROJECT_ID} not found; abort'); raise SystemExit(1)
members = TeamMember.objects.filter(project=p)
if not members.exists():
    print('NO_TEAMMEMBER — run confirm-team first; abort'); raise SystemExit(1)
m = members.first()
m.persona = '${PERSONA_ID}'
m.save(update_fields=['persona'])
print(f'OK set TeamMember.id={m.id} persona=${PERSONA_ID}')
\""

echo "=== [2/5] Trigger a round ==="
ROUND=$(ssh "$SSH" "cd /opt/hivecore-backend && sudo -u www-data /opt/miniconda3/envs/venv-uv/bin/python -c \"
import django, os
os.environ.setdefault('DJANGO_SETTINGS_MODULE','backend.settings')
django.setup()
from api.models import Project
from execution.models import ExecutionRound, ExecutionProgress
from orchestration.tasks import execute_project_a2a
p = Project.objects.get(id=${PROJECT_ID})
last = ExecutionRound.objects.filter(project=p).order_by('-round_number').first()
er = ExecutionRound.objects.create(
    tenant=p.tenant, project=p,
    round_number=(last.round_number + 1) if last else 1,
    requirement_text=(p.description or '')[:2000],
    options={'max_rounds':1, 'parallel':True},
    status='pending',
)
ExecutionProgress.objects.create(execution_round=er, current_phase='queued', total_requirements=1)
execute_project_a2a.apply_async(args=[str(er.id)])
print(er.id)
\"" | tr -d '\r')
echo "Round: $ROUND"

echo "=== [3/5] Wait for ECI container ==="
CG=""
for i in $(seq 1 30); do
  CG=$(aliyun eci DescribeContainerGroups --RegionId cn-hangzhou 2>/dev/null | \
       python3 -c "
import sys, json
d = json.load(sys.stdin)
for cg in d.get('ContainerGroups',[]):
    if '${ROUND:0:8}' in cg.get('ContainerGroupName',''):
        print(cg['ContainerGroupId']); break
")
  [ -n "$CG" ] && break
  sleep 10
  echo "  [$i/30] waiting for ECI..."
done
[ -z "$CG" ] && { echo "TIMEOUT — no ECI for round $ROUND"; exit 1; }
echo "CG: $CG"

echo "=== [4/5] Watch sidecar log for '[Agent] active persona: $PERSONA_ID' ==="
SUCCESS=0
for i in $(seq 1 60); do
  if aliyun eci DescribeContainerLog --RegionId cn-hangzhou \
      --ContainerGroupId "$CG" --ContainerName agent-0 2>/dev/null | \
      grep -q "\[Agent\] active persona: $PERSONA_ID"; then
    echo "MATCH: sidecar loaded persona $PERSONA_ID"
    SUCCESS=1
    break
  fi
  sleep 5
  echo "  [$i/60] waiting for persona log line..."
done

if [ "$SUCCESS" != "1" ]; then
  echo "FAIL: sidecar log never showed '[Agent] active persona: $PERSONA_ID'"
  aliyun eci DescribeContainerLog --RegionId cn-hangzhou \
    --ContainerGroupId "$CG" --ContainerName agent-0 2>/dev/null | tail -60
  exit 1
fi

echo "=== [5/5] Cleanup ECI ==="
aliyun eci DeleteContainerGroup --RegionId cn-hangzhou --ContainerGroupId "$CG" 2>&1 | head -3
ssh "$SSH" "cd /opt/hivecore-backend && sudo -u www-data /opt/miniconda3/envs/venv-uv/bin/python -c \"
import django, os
os.environ.setdefault('DJANGO_SETTINGS_MODULE','backend.settings')
django.setup()
from execution.models import ExecutionRound
ExecutionRound.objects.filter(id='$ROUND').update(status='cancelled')
print('round cancelled')
\""

echo "=== Done — E2E SUCCESS ==="
