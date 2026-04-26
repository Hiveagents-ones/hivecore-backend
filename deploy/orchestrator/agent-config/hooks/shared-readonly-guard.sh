#!/bin/bash
# shared-readonly-guard — PreToolUse hook (Edit|Write|Bash matcher).
#
# Rejects any write-intent operation targeting /workspace/shared/* (or its
# /shared/ bind-mount alias) unless the agent's AGENT_ROLE is code-backend.
# Backend owns the shared/ namespace (api_spec.json, services.json, etc.).
# Other roles must negotiate via ask_peer instead of editing the files
# themselves.
#
# Catches three tool shapes:
#   1. tool_name in {Edit, Write} → check tool_input.file_path
#   2. tool_name == Bash          → scan tool_input.command for write-intent
#                                    tokens targeting shared/ (mv/rm/cp/
#                                    redirect/sed -i/chmod/chown/chattr/
#                                    git add of shared/, etc.)
#   3. anything else              → skip (allow)
#
# Input: JSON on stdin with shape {"tool_name": "...", "tool_input": {...}}.
# Exit 2 with stderr message surfaces the rejection to Claude Code, which
# relays it to the LLM so it can choose a different path.
#
# All failure modes degrade to exit 0 (silent skip) per peer-comm design.
set -u

INPUT=$(cat 2>/dev/null) || exit 0

ROLE="${AGENT_ROLE:-unknown}"
# Contract-owner roles (language-agnostic): any role name containing
# backend/api/platform/server/infra OR the Chinese "后端".
# Replaces hardcoded `code-backend` check — works across arbitrary
# role naming conventions.
ROLE_LC=$(printf '%s' "$ROLE" | tr '[:upper:]' '[:lower:]')
if printf '%s' "$ROLE_LC" | grep -qE '(^|[^a-z])(backend|api[-_]|platform|server|infra)' \
        || printf '%s' "$ROLE" | grep -q '后端'; then
    exit 0
fi

# ── Parse tool_name + relevant fields via env-passed input ─────────────
# Using env var (not heredoc) avoids the `python3 - <<EOF | pipe` trap
# where the heredoc steals python's stdin.
TOOL_NAME=$(SRG_INPUT="$INPUT" python3 -c "
import json, os, sys
try:
    d = json.loads(os.environ.get('SRG_INPUT', ''))
    sys.stdout.write(str(d.get('tool_name', '')))
except Exception:
    pass
" 2>/dev/null) || exit 0

FILE_PATH=$(SRG_INPUT="$INPUT" python3 -c "
import json, os, sys
try:
    d = json.loads(os.environ.get('SRG_INPUT', ''))
    ti = d.get('tool_input', {}) or {}
    sys.stdout.write(str(ti.get('file_path', '') if isinstance(ti, dict) else ''))
except Exception:
    pass
" 2>/dev/null) || exit 0

COMMAND=$(SRG_INPUT="$INPUT" python3 -c "
import json, os, sys
try:
    d = json.loads(os.environ.get('SRG_INPUT', ''))
    ti = d.get('tool_input', {}) or {}
    sys.stdout.write(str(ti.get('command', '') if isinstance(ti, dict) else ''))
except Exception:
    pass
" 2>/dev/null) || exit 0

# ── Case 1: Edit / Write ────────────────────────────────────────────
# Two rejections:
#   1a. file_path under /workspace/shared/*  (existing shared-only-owner)
#   1b. file_path in own repo but names a contract artifact (v119.14
#       contract-fabrication guard) — any non-owner trying to define
#       API versions / endpoint overrides / schema specs themselves
#       instead of asking backend.
case "$TOOL_NAME" in
    Edit|Write|NotebookEdit|MultiEdit)
        case "$FILE_PATH" in
            /workspace/shared/*|/shared/*)
                REJECT_REASON="Edit/Write to $FILE_PATH"
                ;;
            *)
                # v119.14 — contract-fabrication check.
                # Match language-agnostic file name patterns that look
                # like API contract definitions (owner should be
                # contract-backend; everyone else must ask_peer).
                BN=$(basename "$FILE_PATH" 2>/dev/null)
                # Strip extension for name-matching.
                STEM="${BN%.*}"
                # Lowercase for case-insensitive match.
                STEM_LC=$(printf '%s' "$STEM" | tr '[:upper:]' '[:lower:]')
                # Allowed extensions (7 language families + industry):
                #   .ts .tsx .js .jsx .mjs .cjs .json .yaml .yml
                #   .py .go .java .rs .rb .php .kt .scala .cs
                #   .graphql .gql .proto
                EXT="${BN##*.}"
                case "$EXT" in
                    ts|tsx|js|jsx|mjs|cjs|json|yaml|yml|\
                    py|go|java|rs|rb|php|kt|scala|cs|\
                    graphql|gql|proto)
                        ;;
                    *)
                        # Unknown ext — not a contract artifact candidate.
                        exit 0
                        ;;
                esac
                # Contract-shape name match (two patterns, case-
                # insensitive via STEM_LC, language-agnostic):
                # 1. Industry-standard bare names: openapi.*, swagger.*
                # 2. api/endpoint/route + contract keyword as substring
                #    (works across camelCase, snake_case, PascalCase,
                #    combined forms like "apiVersionConfig").
                IS_FAB=0
                if printf '%s' "$STEM_LC" | grep -qE '^(openapi|swagger)([._-]|$)'; then
                    IS_FAB=1
                elif printf '%s' "$STEM_LC" | grep -qE '^(api|endpoint|route)'; then
                    # Must also contain a contract-shape keyword as
                    # substring (rules out innocent "apiClient" /
                    # "apiTypes" / "routeList").
                    if printf '%s' "$STEM_LC" | grep -qE '(version|spec|contract|schema|override|endpoints?|registry|catalog|map)'; then
                        IS_FAB=1
                    fi
                fi
                if [ "$IS_FAB" = "1" ]; then
                    # Not a contract file — exit silently if role is a
                    # contract-owner role (any role name containing
                    # backend/api/platform/server/infra).  Language-
                    # agnostic role match.
                    ROLE_LC=$(printf '%s' "$ROLE" | tr '[:upper:]' '[:lower:]')
                    if printf '%s' "$ROLE_LC" | grep -qE '(backend|api[-_]|platform|server|infra)' \
                            || printf '%s' "$ROLE" | grep -q '后端'; then
                        exit 0
                    fi
                    REJECT_REASON="fabricating API contract file $BN (role=$ROLE may not define API contract shape)"
                    REJECT_VARIANT="contract-fabrication"
                else
                    exit 0
                fi
                ;;
        esac
        ;;

    # ── Case 2: Bash — scan command for write-intent against shared ────
    Bash)
        [ -z "$COMMAND" ] && exit 0

        # Fast-path: if the command doesn't mention shared/ at all, allow.
        if ! printf '%s' "$COMMAND" | grep -qE '(^|[^a-zA-Z0-9/_-])(/workspace/shared|/shared)([/ ]|$)'; then
            exit 0
        fi

        # Write-intent patterns. Conservative — if ANY match, reject.
        # Covers mutation commands + I/O redirection.
        if printf '%s' "$COMMAND" | grep -qE '\b(mv|rm|rmdir|cp|mkdir|touch|ln|chmod|chown|chattr|install|dd|truncate|patch|sed[[:space:]]+-i|git[[:space:]]+add)\b.*(/workspace/shared|/shared)'; then
            REJECT_REASON="Bash command: $(printf '%s' "$COMMAND" | head -c 200)"
        elif printf '%s' "$COMMAND" | grep -qE '(>|>>|\btee\b).*(/workspace/shared|/shared)'; then
            REJECT_REASON="Bash redirection writes to shared: $(printf '%s' "$COMMAND" | head -c 200)"
        else
            # Mentions shared but no write intent (cat / ls / grep / find / etc.) — allow.
            exit 0
        fi
        ;;

    *)
        exit 0
        ;;
esac

if [ "${REJECT_VARIANT:-}" = "contract-fabrication" ]; then
cat >&2 <<EOF
[contract-guard] BLOCKED: fabricating API contract in own repo.
File "$BN" names a contract artifact (version list / endpoint
overrides / schema spec).  Contract shape must be defined ONCE in
/workspace/shared/contracts/api_spec.json by the backend owner — not
duplicated inside consumer repos.

role=$ROLE (contract-owner roles contain: backend/api/platform/
server/infra — yours does not).

Correct action:
  mcp__peer-comm__ask_peer(
    peer="<backend agent_id>",
    question="I need XXX API version/endpoint/schema.  Please write
    it into /workspace/shared/contracts/api_spec.json and notify me."
  )
  Then Read /workspace/shared/contracts/api_spec.json to consume
  the contract after it is written.

Bypass (rename if actually consumer-side):
  - apiClient.{ts,py,go,...}     — consumer HTTP client
  - apiTypes.{ts,py,...}          — consumer-side type aliases
  - <feature>Service.ts           — per-feature service wrapper
  - codegen/*                     — generated from shared/contracts/*

Blocked: $REJECT_REASON
EOF
else
cat >&2 <<EOF
/workspace/shared/ is read-only for your role (AGENT_ROLE=$ROLE).
Only contract-owner roles (backend/api/platform/server/infra/后端)
own shared/ (api_spec.json, services.json, contracts/, messages/).
shared/ is orchestrator-managed cross-agent comms — **not** a git
repo, **not** part of your workspace.

If you need an API contract change (new endpoint, schema update,
owner reassignment) or a service port registration, negotiate via
peer-comm instead of touching the file:

  mcp__peer-comm__ask_peer(
    peer="<backend agent_id>",
    question="I need <METHOD> <path> with <schema>. Please add to api_spec.json and publish."
  )

Blocked: $REJECT_REASON
EOF
fi
exit 2
