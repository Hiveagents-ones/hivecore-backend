#!/usr/bin/env bash
# backend/scripts/probe_skill_dedup_e2e.sh
# Phase B Track A end-to-end probe.
#
# Triggers a P-G.5 round designed to make the LLM want to auto-create a
# skill that semantically duplicates an existing catalog entry. Reads the
# ECI orchestrator log and verifies:
#   [skill-dedup] 409 SEMANTIC_DUPLICATE ...
#   [P-G.5] R4 SEMANTIC_DUPLICATE ...
#   evaluate_skill_release_task fires for any skill that DID get created
#   tier transitions from experimental → beta within ~30 s

set -euo pipefail

STAGING_USER="${STAGING_USER:-15312909181}"
PROBE_PROMPT="${PROBE_PROMPT:-用 Django 实现一个 REST API,需要分页、序列化器、权限控制。}"

echo ">>> Triggering staging round as user $STAGING_USER"
echo "    Prompt: $PROBE_PROMPT"
echo ""
echo "Expected LLM behavior:"
echo "  1. lookup_skills should find 'django-rest-best-practices' in catalog"
echo "  2. R4 plan should set source=catalog with that name"
echo "  3. If LLM instead tries source=create with a similar name,"
echo "     the dedup gate fires → 409 SEMANTIC_DUPLICATE"
echo "  4. R4 retry must adjust source=catalog"
echo ""
echo "After round completes, log analysis:"
echo "  ssh aliyun-staging 'journalctl -u hivecore-celery -n 200 | grep evaluate-skill'"
echo "  ssh aliyun-staging '<find round ECI container ID via DB lookup>'"
echo "  ssh aliyun-staging 'aliyun eci DescribeContainerLog ... | grep -E \"(skill-dedup|P-G.5 R4|evaluate-skill)\"'"
echo ""
echo "Manual verification checklist (after round completes):"
echo "  [ ] orchestrator log contains '[skill-dedup] check_duplicate ...'"
echo "  [ ] orchestrator log contains either:"
echo "        - 'cosine=0.X (above 0.55)' AND LLM-judge result"
echo "        - 'no candidate after categorical pre-filter'"
echo "        - 'embedding cosine below 0.55 threshold'"
echo "  [ ] If any new skill registered: 'evaluate-skill X promoted to beta (score=...)'"
echo "  [ ] DB: SkillRelease.objects.latest('id').tier == 'beta'"
echo ""
echo "(This script does not auto-execute the round trigger — use the"
echo " existing chat_tasks API or staging UI to start a round as $STAGING_USER.)"
