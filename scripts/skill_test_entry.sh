#!/usr/bin/env bash
# backend/scripts/skill_test_entry.sh
# Entry point for skill-test ECI container (Roadmap 阶段 2 G1).
#
# Invoked by SkillTestRunner once full ECI integration is wired
# (TODO(eci-launch) in orchestration/composer/skill_test_runner.py).
# Fetches the skill bundle from OSS, mounts it into the Claude Code
# skills directory, runs `claude --print` against the scenario prompt,
# and POSTs the captured output back to the backend.
set -euo pipefail

: "${SKILL_OSS_URL:?must be set}"
: "${SKILL_NAME:?must be set}"
: "${SCENARIO_PROMPT:?must be set}"
: "${BACKEND_URL:?must be set}"
: "${RUN_ID:?must be set}"
: "${BACKEND_TOKEN:?must be set}"

mkdir -p /home/node/.claude/skills/"$SKILL_NAME"
curl -sSL "$SKILL_OSS_URL" -o /tmp/skill.tar.gz
tar xzf /tmp/skill.tar.gz -C /home/node/.claude/skills/"$SKILL_NAME"

SCENARIO_OUTPUT=$(claude --print "$SCENARIO_PROMPT" --max-turns 10 2>&1 || echo "ERROR")

# POST result back to the backend
curl -sSL -X POST "$BACKEND_URL/api/v1/skill-test-runs/$RUN_ID/result/" \
  -H "Authorization: Bearer $BACKEND_TOKEN" \
  -H "Content-Type: application/json" \
  -d "$(jq -nc --arg out "$SCENARIO_OUTPUT" '{output: $out}')"
