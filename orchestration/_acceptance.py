# -*- coding: utf-8 -*-
"""Acceptance validation module for container orchestration.

Extracted from ContainerOrchestrator to keep acceptance logic
self-contained and independently testable.

Two-phase validation flow:
    Phase 1 (Preparation): Analyze project, install tools, start services.
    Phase 2 (Validation):  Multi-phase validation (technical, fulfillment, UX).

Scoring uses a separate LLM via OpenAI-compatible function calling,
with a regex-based fallback parser.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import stat
import subprocess
import time
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from .sse_bridge import SSEBridge
    from .workspace_manager import WorkspaceManager

# ``execution.storage`` is a Django app that only exists in the ECS process,
# NOT in the ECI orchestrator container where the bundle is unpacked.
# A top-level import would crash module load with ModuleNotFoundError and
# kill the entire acceptance pipeline (which is what happened in
# round 4e89db5c-... — see [feedback_eci_bundle_deploy] for the
# bundle-vs-image runtime gap). Resolve lazily; callers must check for None.
try:
    from execution.storage import upload_to_s3  # type: ignore[import-not-found]
except ImportError:
    upload_to_s3 = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

# Return code for circuit-breaker kills (distinct from idle watchdog's -1)
_LOOP_RC = -2
_LOOP_WINDOW = 10      # sliding window size
_LOOP_THRESHOLD = 3    # same pattern N times = loop

# The orchestrator Docker image installs Playwright globally with npm and
# downloads the matching browser revision into this shared cache.  Acceptance
# probes must use these absolute paths together; a delivery repo may contain a
# different local Playwright version that would otherwise shadow the image CLI.
_GLOBAL_NODE_BINARY = "/usr/local/bin/node"
_GLOBAL_PLAYWRIGHT_CLI = "/usr/local/lib/node_modules/playwright/cli.js"
_GLOBAL_PLAYWRIGHT_MODULE = "/usr/local/lib/node_modules/playwright"
_PLAYWRIGHT_BROWSERS_PATH = "/opt/playwright-browsers"


# -----------------------------------------------------------------------
# Helpers
# -----------------------------------------------------------------------

def _normalize_bash_desc(desc: str) -> str:
    """Normalize a Bash command description for loop detection.

    Strips ``export VAR=...`` prefixes and inline token/JWT values
    so that commands testing *different* API endpoints are not
    mistakenly flagged as identical.

    Also preserves URL paths for curl commands so different endpoints
    don't collapse to the same signature.
    """
    import re
    # Remove leading "export VAR=VALUE && " or "export VAR=VALUE; "
    desc = re.sub(
        r'^(export\s+\w+=\S+\s*[;&]+\s*)+', '', desc,
    ).strip()
    # Remove inline VAR=VALUE prefixes (e.g. "TOKEN=xxx && curl ...")
    desc = re.sub(
        r'^(\w+="[^"]*"\s*[;&]+\s*)+', '', desc,
    ).strip()
    desc = re.sub(
        r'^(\w+=\S+\s*[;&]+\s*)+', '', desc,
    ).strip()
    # Collapse inline JWT tokens (long base64 strings)
    desc = re.sub(
        r'eyJ[A-Za-z0-9_-]{20,}[.][A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)?',
        '<TOKEN>', desc,
    )
    # For curl commands, emphasize the URL path (so different endpoints
    # produce different signatures).  Extract first URL and prefix it.
    if 'curl' in desc[:20]:
        m = re.search(r'https?://[^\s\'"]+', desc)
        if m:
            url_path = m.group(0)
            # Strip query string so /api/x?y=1 and /api/x?y=2 same
            url_path = url_path.split('?')[0]
            desc = f"curl {url_path}"
    return desc


# Commands that are safe to repeat — never trigger circuit breaker
_CIRCUIT_BREAKER_WHITELIST = (
    "git push",       # multiple pushes across subtasks are legitimate
    "git pull",
    "git fetch",
    "git commit",
    "git status",
    "git log",
    "git diff",
    "npm install",    # may retry with different packages
    "pip install",
    "apt install",
    "apt-get install",
    "mvn ",           # Maven compile/package varies by flags
)


def _is_whitelisted(desc: str) -> bool:
    """Return True if command is safe to repeat (never flag as loop)."""
    low = desc.lower().strip()
    return any(low.startswith(w) for w in _CIRCUIT_BREAKER_WHITELIST)


def _detect_loop(recent: list[dict]) -> tuple[bool, str]:
    """Detect repetitive patterns in a sliding window of tool calls.

    Returns:
        (is_loop, description) tuple.
    """
    if len(recent) < _LOOP_THRESHOLD:
        return False, ""

    descs = []
    for t in recent:
        d = t["desc"][:300]
        if t["name"] in ("Bash", "bash"):
            d = _normalize_bash_desc(d)
        descs.append(d[:100])

    # Pattern 1: Same command repeated N times
    from collections import Counter
    counts = Counter(descs)
    for desc, count in counts.most_common(3):
        if count >= _LOOP_THRESHOLD:
            # Skip whitelisted commands (git push, npm install, etc.)
            if _is_whitelisted(desc):
                continue
            return True, f"repeated {count}x: {desc}"

    # Pattern 2: TaskOutput polling same task 3+ times
    polls = [t for t in recent if "TaskOutput" in t["name"]]
    if len(polls) >= _LOOP_THRESHOLD:
        targets = [t["desc"] for t in polls]
        if len(set(targets)) == 1:
            return True, f"polling same task {len(polls)}x: {targets[0]}"

    # Pattern 3: install → check → remove → install cycle
    cycle_kw = ("npm install", "rm -rf", "yarn install", "yarn add",
                "npm cache clean", "pnpm install")
    cycle_hits = sum(
        1 for d in descs
        if any(k in d.lower() for k in cycle_kw)
    )
    if cycle_hits >= 4:
        return True, "install/remove cycle detected"

    return False, ""


def _format_tool_desc(tool_name: str, tool_input: dict[str, Any]) -> str:
    """Build a short human-readable description for a tool call."""
    if tool_name in ("Bash", "bash"):
        cmd = tool_input.get("command", "")
        return cmd[:300] if cmd else "执行命令"
    if tool_name in ("Read", "read"):
        return tool_input.get("file_path", "读取文件")[:200]
    if tool_name in ("Edit", "Write"):
        return tool_input.get("file_path", "编辑文件")[:200]
    if tool_name in ("Grep", "grep"):
        pattern = tool_input.get("pattern", "")
        return f"搜索: {pattern[:100]}" if pattern else "搜索文件"
    for v in tool_input.values():
        s = str(v)[:200]
        if s:
            return s
    return tool_name


# P0.3b — UX network-request contract matching (v101).
# Parses lines emitted by the UX validator of the form
#   NETWORK: <METHOD> <url> → <status>
# and returns (contract_hits, mock_indicators, total).
# contract_hits counts URLs whose path matches a declared contract
# path (prefix match, ignore query string). mock_indicators counts
# URLs that look hard-coded (hosted on /mock/, data: URIs, localhost
# non-service port, etc.).
# v137 — extended to also match Playwright MCP's native output format,
# which the acceptance LLM frequently copies verbatim into the report
# instead of reformatting to the spec'd "NETWORK: METHOD url → status"
# string.  Round 491 v133 RCA: Playwright captured 12 valid requests
# but ux_network.captured_at_all stayed False because every line in
# the LLM's report looked like ``[GET] http://localhost:3000/x => [404]``
# and the old anchored ``NETWORK:`` regex skipped them all → UX cap
# triggered → score crushed.  v137 accepts both shapes.
#
# Matched forms (one per line, ``^`` anchored in multiline mode):
#   ``NETWORK: GET /api/x → 200``
#   ``NETWORK: POST /api/x -> 404``
#   ``[GET] http://localhost:3000/api/x => [404] Not Found``
#   ``[POST] /api/auth/login => [401]``
_NETWORK_LINE = re.compile(
    r"^(?:NETWORK:\s*\[?|\[)(\w+)\]?\s+(\S+)\s*(?:→|->|=>)\s*\[?(\d+)",
    re.MULTILINE,
)
_MOCK_INDICATORS = (
    "/mock/", "/__mock__/", "data:image",
    "example.com", "placeholder", "lorem",
)


def _make_screenshot_key(round_id: str, inner_round: int, ts: float) -> str:
    """Build the S3 key for an acceptance UX screenshot.

    Args:
        round_id (`str`):
            Execution round UUID.
        inner_round (`int`):
            Current inner round (1-based).
        ts (`float`):
            Unix timestamp (seconds, fractional ok).

    Returns:
        `str`:
            S3 key like ``acceptance/{round_id}/inner_{N}/screenshot_{ts_ms}.png``.
    """
    ts_ms = int(ts * 1000)
    return f"acceptance/{round_id}/inner_{inner_round}/screenshot_{ts_ms}.png"


# P2: the PostToolUse MCP-Hook (installed by container_orchestrator,
# see the ``log-mcp-result.sh`` writer) appends one line per MCP call to
# ``/tmp/mcp-hook.log`` of the form
#   ``[MCP-Hook] <tool> → <tool_response[:500]>``
# The ``browser_network_requests`` responses carry the raw request list
# straight from Playwright, so parsing them avoids depending on the
# acceptance LLM re-transcribing the log into ``NETWORK:`` lines (which it
# frequently drops or reformats — round 491 v133 RCA).
# 来源: orchestration/container_orchestrator.py:22296 log-mcp-result.sh writer
_HOOK_NETWORK_TOOL = "mcp__playwright__browser_network_requests"
_HOOK_MCP_LOG_PATH = "/tmp/mcp-hook.log"


def _extract_network_from_hook_log(
    log_path: str = _HOOK_MCP_LOG_PATH,
) -> str:
    """Return raw Playwright network payloads captured by the MCP-Hook.

    Reads ``log_path`` and concatenates the ``tool_response`` portion of
    every ``browser_network_requests`` hook line into a single text blob
    that ``_NETWORK_LINE`` can parse — the same shape the regex already
    handles (``[GET] http://… => [404]``), but sourced from the raw tool
    return instead of the LLM's re-transcription.

    NOTE: hook payloads are truncated to 500 chars upstream, so a request
    list longer than a few entries per call is only partially captured.
    This is a best-effort structured source; the caller keeps the
    ux_report regex as a fallback.

    Args:
        log_path (`str`):
            Path to the MCP-Hook log (default ``/tmp/mcp-hook.log``).

    Returns:
        `str`:
            Newline-joined raw payloads, or ``""`` when the log is absent
            or contains no network_requests lines.
    """
    try:
        with open(log_path, encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return ""
    payloads: list[str] = []
    for ln in lines:
        if _HOOK_NETWORK_TOOL not in ln:
            continue
        _, _, rest = ln.partition("→")
        rest = rest.strip()
        if rest:
            payloads.append(rest)
    return "\n".join(payloads)


def _analyze_ux_network(
    ux_report: str,
    contracts: list[dict],
    hook_network_text: str = "",
) -> dict:
    """Return {hit, mock, total, captured_at_all, captured_from} so
    acceptance can decide on the UX cap. Pure function, easily unit-tested.

    When ``hook_network_text`` (raw Playwright captures from the MCP-Hook
    log, see :func:`_extract_network_from_hook_log`) is non-empty it is
    used as the primary source — structured capture straight from the
    tool.  Otherwise the analyser falls back to scanning ``ux_report``,
    which relies on the acceptance LLM having transcribed the network log
    into parseable lines.
    """
    contract_paths = {
        (c.get("path") or "").split("?")[0]
        for c in contracts
        if c.get("path")
    }
    if (hook_network_text or "").strip():
        source = hook_network_text
        captured_from = "mcp_hook"
    else:
        source = ux_report or ""
        captured_from = "report"
    hit = 0
    mock = 0
    total = 0
    for m in _NETWORK_LINE.finditer(source):
        _method, url, _status = m.group(1), m.group(2), m.group(3)
        total += 1
        path_only = url.split("?")[0]
        # strip host portion
        if "://" in path_only:
            path_only = "/" + path_only.split("/", 3)[-1]
        if any(cp and cp in path_only for cp in contract_paths):
            hit += 1
        if any(ind in url.lower() for ind in _MOCK_INDICATORS):
            mock += 1
    return {
        "hit": hit,
        "mock": mock,
        "total": total,
        "captured_at_all": total > 0,
        "captured_from": captured_from,
    }


# v104 #1-A: file ownership map from consensus repos.
# Acceptance routes failed requirements to agents.  When per_req
# has no file hint (common) or git blame fails (common too), fall
# back to matching file path prefix against repo name from
# consensus.  Repos already carry `agents` list, so this maps
# file → owning agent without any new data source.

def _build_file_ownership_map(
    repos: list[dict] | None,
) -> dict[str, list[str]]:
    """Return {repo_name: [agent_id, ...]} from consensus repos."""
    out: dict[str, list[str]] = {}
    for r in repos or []:
        if not isinstance(r, dict):
            continue
        name = r.get("name")
        agents = r.get("agents")
        if not isinstance(name, str) or not name:
            continue
        if not isinstance(agents, list):
            continue
        owners = [a for a in agents if isinstance(a, str) and a]
        if owners:
            out[name] = owners
    return out


def _build_file_prefix_ownership_map(
    repos: list[dict] | None,
) -> dict[str, str]:
    """Return ``{repo_prefix: agent_id}`` for use with :func:`_resolve_owners`.

    Each consensus repo yields one entry whose key is ``<name>/``
    (directory prefix, matched by ``_file_matches_pattern``) and whose
    value is the preferred single owner — the ``scaffold_agent`` if
    present, else the first agent listed.

    Multi-agent repos thus still map to one canonical owner at the
    prefix level; ``_route_action_item`` will only flag an item as
    ``collaborative`` when the files genuinely span two *different*
    repos (and hence different agents).

    Args:
        repos (`list[dict] | None`):
            Consensus ``repos`` list (each entry has ``name``,
            ``agents``, optionally ``scaffold_agent``).

    Returns:
        `dict[str, str]`:
            Prefix → agent_id map.  Empty when repos is empty / all
            entries malformed.
    """
    out: dict[str, str] = {}
    for r in repos or []:
        if not isinstance(r, dict):
            continue
        name = r.get("name")
        agents = r.get("agents")
        if not isinstance(name, str) or not name:
            continue
        if not isinstance(agents, list):
            continue
        valid = [a for a in agents if isinstance(a, str) and a]
        if not valid:
            continue
        preferred = r.get("scaffold_agent")
        owner = (
            preferred
            if isinstance(preferred, str) and preferred in valid
            else valid[0]
        )
        # Directory-prefix key — matches any file under the repo dir.
        out[f"{name}/"] = owner
    return out


def _resolve_owner_for_file(
    file_path: str | None,
    ownership_map: dict[str, list[str]],
) -> str | None:
    """Return first agent_id whose repo name matches the leading
    path segment of file_path.  None if no match.
    """
    if not file_path or not ownership_map:
        return None
    stripped = file_path.lstrip("/")
    if "/" in stripped:
        first = stripped.split("/", 1)[0]
    else:
        first = stripped
    owners = ownership_map.get(first)
    if owners:
        return owners[0]
    return None


# v105 P4.13: acceptance-prep cross-round cache.  Prep phase does
# an LLM call costing ~$0.30 and ~30s per round.  Once the project
# layout is stable, the prep output is essentially identical across
# rounds — reuse the first round's summary.

_PREP_CACHE_FILE = "acceptance_tooling.json"


def _write_prep_cache(
    shared_dir: str | None,
    summary: str,
    usage: dict | None,
) -> None:
    """Persist first round's prep output for later reuse."""
    import datetime as _dt
    import json as _json
    import os as _os

    if not shared_dir:
        return
    path = _os.path.join(shared_dir, _PREP_CACHE_FILE)
    payload = {
        "summary": summary,
        "usage": usage or {},
        "written_at": _dt.datetime.now(
            _dt.timezone.utc,
        ).isoformat(),
    }
    try:
        _os.makedirs(shared_dir, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            _json.dump(payload, f, ensure_ascii=False, indent=2)
    except OSError:
        logger.warning(
            "Failed to write acceptance_tooling.json at %s", path,
        )


def _read_prep_cache(shared_dir: str | None) -> dict | None:
    """Return {summary, usage, written_at} or None."""
    import json as _json
    import os as _os

    if not shared_dir:
        return None
    path = _os.path.join(shared_dir, _PREP_CACHE_FILE)
    if not _os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return _json.load(f)
    except (OSError, ValueError):
        return None


# v105 P2.9: merge multiple tool_use blocks from a single LLM
# response.  Anthropic API occasionally emits two submit_score
# tool_use blocks (e.g. a "first pass" then "correction"); the
# legacy code took only the first.  Merging later-wins semantics
# matches LLM intent — the final block is the corrected output.

def _salvage_json_list(text: str) -> list:
    """Recover complete leading objects from a truncated JSON array string.

    A max_tokens-truncated LLM response often looks like
    ``[{...}, {...}, {"id": "req-x", "passed": tr`` — ``json.loads``
    rejects it wholesale even though most entries are intact.  Walk the
    array with ``raw_decode`` and return every complete element; the
    truncated tail is dropped.

    Args:
        text (`str`):
            Candidate JSON array text (possibly truncated).

    Returns:
        `list`:
            Complete decoded elements (empty when none can be recovered).
    """
    s = (text or "").lstrip()
    if not s.startswith("["):
        return []
    decoder = json.JSONDecoder()
    idx, out = 1, []
    n = len(s)
    while idx < n:
        while idx < n and s[idx] in " \t\r\n,":
            idx += 1
        if idx >= n or s[idx] == "]":
            break
        try:
            obj, end = decoder.raw_decode(s, idx)
        except (json.JSONDecodeError, ValueError):
            break
        out.append(obj)
        idx = end
    return out


def _merge_tool_use_blocks(
    blocks: list | None,
    tool_name: str,
) -> dict | None:
    """Merge all tool_use blocks matching tool_name.  Later block
    keys override earlier ones.  Returns None if no matching block.
    """
    merged: dict = {}
    found = False
    for b in blocks or []:
        if getattr(b, "type", None) != "tool_use":
            continue
        if getattr(b, "name", None) != tool_name:
            continue
        inp = getattr(b, "input", None)
        if isinstance(inp, dict):
            merged.update(inp)
            found = True
    return merged if found else None


# v104 #1-B: resolve rdata.owner enum → agent_id using file
# ownership map.  fullstack/shared_contract/unknown → None so
# the existing defer path handles them (or T3's dual-owner
# duplication kicks in for shared_contract).

_OWNER_ROLE_TO_REPO = {
    "backend": "backend",
    "frontend": "frontend",
    # v108 T5: enum migrated design→ui; the map still points at the
    # 'design' repo (if any) because the repo name is determined by
    # consensus, not the enum.  T6 rewrites this helper entirely.
    "ui": "design",
    "design": "design",  # legacy value — tolerated for stored rdata
}


# v108 T6: owner role alias table used by the new _resolve_owners
# resolver.  Each enum value maps to one or more role substrings we
# accept as matching an active agent's role string.  'ui' and
# 'design' are synonyms (frontend agents sometimes label themselves
# either way); 'contract' falls back to backend because API spec
# contracts are typically owned by backend in current consensus.
_OWNER_ROLE_ALIASES: dict[str, list[str]] = {
    "frontend": ["frontend", "fe"],
    "backend": ["backend", "be"],
    "ui": ["ui", "design"],
    "design": ["design", "ui"],
    "contract": ["contract", "backend"],
    "shared_contract": ["contract", "backend"],
}


def _file_matches_pattern(file_path: str, pattern: str) -> bool:
    """Return True if ``file_path`` matches ``pattern``.

    Pattern semantics:
    - Pattern ending in ``/`` → directory prefix match.
    - Pattern containing ``*`` or ``?`` → fnmatch glob.
    - Otherwise → exact equality.

    Leading slashes on ``file_path`` are stripped for prefix matching.
    """
    import fnmatch

    if not file_path or not pattern:
        return False
    fp = file_path.lstrip("/")
    pat = pattern.lstrip("/")
    if pattern.endswith("/"):
        return fp.startswith(pat)
    if "*" in pat or "?" in pat:
        return fnmatch.fnmatch(fp, pat)
    return fp == pat


def _match_by_pattern(
    file_path: str,
    ownership_map: dict[str, str],
) -> str | None:
    """Find agent_id in ``ownership_map`` whose key matches ``file_path``.

    Treats ownership_map keys as prefixes / globs.  Longest matching
    key wins — useful when a general prefix like ``frontend/`` is
    overridden by a more specific one like ``frontend/src/legacy/``.

    Returns the agent_id, or ``None`` if nothing matches.
    """
    best: str | None = None
    best_len = -1
    for pattern, aid in (ownership_map or {}).items():
        if not isinstance(pattern, str) or not isinstance(aid, str):
            continue
        if not _file_matches_pattern(file_path, pattern):
            continue
        if len(pattern) > best_len:
            best = aid
            best_len = len(pattern)
    return best


def _role_to_agent(
    role: str,
    active_agents: list,
) -> str | None:
    """Return the first agent in ``active_agents`` whose role matches.

    ``active_agents`` may be a list of plain agent-id strings (role
    info unavailable → no match possible) or a list of dicts with
    ``agent_id`` + ``role`` keys.  Role matching uses substring on
    the alias list from ``_OWNER_ROLE_ALIASES``.
    """
    if not role or not active_agents:
        return None
    targets = _OWNER_ROLE_ALIASES.get(role, [role])
    for a in active_agents:
        if isinstance(a, dict):
            a_role = str(a.get("role") or "").lower()
            if not a_role:
                continue
            if any(t in a_role for t in targets):
                return a.get("agent_id")
    return None


# Module-level counter for round-robin; stable across calls so
# repeated resolutions within a single acceptance round spread
# items across agents instead of piling onto the first one.
_rr_index = 0


def _next_round_robin(active_agents: list) -> str:
    """Pick an active agent in round-robin fashion.

    Returns ``"unassigned"`` as a safe non-crashing placeholder when
    no agents are active — callers can still store the item and the
    defer path will pick it up.
    """
    global _rr_index
    if not active_agents:
        return "unassigned"
    ids: list[str] = []
    for a in active_agents:
        if isinstance(a, dict):
            aid = a.get("agent_id")
            if isinstance(aid, str) and aid:
                ids.append(aid)
        elif isinstance(a, str) and a:
            ids.append(a)
    if not ids:
        return "unassigned"
    aid = ids[_rr_index % len(ids)]
    _rr_index += 1
    return aid


def _resolve_owners(
    rdata: dict,
    ownership_map: dict[str, str],
    active_agents: list,
) -> list[str]:
    """Resolve action-item owners.  Always returns ``≥1`` agent_id.

    Priority chain:

    1. Exact file match in ``ownership_map`` against
       ``rdata.affected_files``.
    2. Pattern / prefix match against ownership_map keys
       (longest prefix wins).
    3. ``rdata.owner`` role → first active agent whose role matches
       via ``_OWNER_ROLE_ALIASES``.
    4. Round-robin over ``active_agents`` (last resort).

    **Invariants:**
    - Never returns an empty list.
    - Never returns the literal string ``"fullstack"``.

    Args:
        rdata (`dict`):
            A failing requirement dict — expects optional
            ``affected_files`` list and optional ``owner`` enum
            string (per submit_requirements schema in T5).
        ownership_map (`dict[str, str]`):
            File-path / prefix → agent_id map.  Keys may be exact
            file paths, directory prefixes (ending in ``/``), or
            fnmatch globs.
        active_agents (`list`):
            Either a list of ``agent_id`` strings or a list of
            dicts with ``agent_id`` + ``role`` keys.

    Returns:
        `list[str]`:
            One or more distinct agent_ids, sorted.  Never contains
            ``"fullstack"`` and never empty.
    """
    owners: set[str] = set()

    # Tier 1 & 2: affected_files → ownership_map (exact then pattern)
    if isinstance(rdata, dict):
        for f in rdata.get("affected_files") or []:
            if not isinstance(f, str) or not f:
                continue
            aid = ownership_map.get(f) if ownership_map else None
            if not aid:
                aid = _match_by_pattern(f, ownership_map or {})
            if aid and aid != "fullstack":
                owners.add(aid)
    if owners:
        return sorted(owners)

    # Tier 3: owner role → matching active agent
    role = None
    if isinstance(rdata, dict):
        role = rdata.get("owner")
    if isinstance(role, str) and role and role != "fullstack":
        aid = _role_to_agent(role, active_agents)
        if aid and aid != "fullstack":
            return [aid]

    # Tier 4: round-robin last resort — never return fullstack / empty
    fallback = _next_round_robin(active_agents)
    if fallback == "fullstack":  # defensive
        fallback = "unassigned"
    return [fallback]


# v108 T5: LLM sometimes still omits owner/affected_files despite
# the schema's required list (rare but observed).  This helper lets
# the scoring loop detect missing fields and trigger a retry call.
#
# Only failing requirements are checked — passing items legitimately
# don't need owner/affected_files (there's nothing to route).

def _canonicalize_req_id(rid: str, req_ids_set: set[str]) -> str | None:
    """v117-C1: map a possibly-sub-id requirement id to a main req_id.

    Main req_ids look like ``req-1553.a`` (one dot, letter suffix).
    Sub-id forms seen in production:
      - ``req-1553.a-sub1`` (dash-sub suffix)
      - ``req-1553.a.1`` (extra numeric segment)

    Returns the canonical main req_id if it maps into ``req_ids_set``,
    otherwise ``None``.

    Args:
        rid (`str`):
            The requirement id to canonicalize.
        req_ids_set (`set[str]`):
            The set of valid main req_ids.

    Returns:
        `str | None`:
            The canonical main req_id or ``None`` if not mappable.
    """
    if not rid:
        return None
    if rid in req_ids_set:
        return rid
    # strip "-sub<N>" suffix (or any "-*" after a legal main id)
    base = rid.split("-sub", 1)[0]
    if base in req_ids_set:
        return base
    # strip trailing ".<N>" (extra numeric segment after letter)
    parts = base.split(".")
    if len(parts) >= 3:
        trimmed = ".".join(parts[:2])
        if trimmed in req_ids_set:
            return trimmed
    return None


def _missing_required_req_fields(
    results: list[dict] | None,
    req_ids: list[str] | None = None,
) -> list[str]:
    """Return ids of failing requirements that are missing required
    fields.

    v115-3a: id validation added. An item is flagged if:
    - id is empty or not a non-empty string, OR
    - id does not match one of expected ``req_ids`` exactly (rejects
      sub-id format like ``req-1569.a`` from v112-7 checkpoint
      feature), OR
    - owner is not in enum, OR
    - affected_files is empty.

    Args:
        results (`list[dict] | None`):
            The ``results`` array from the LLM's submit_requirements
            tool call.
        req_ids (`list[str] | None`, optional):
            Expected requirement IDs. If empty/None, skip id match
            check (backward-compat for tests / paths not knowing
            req_ids).

    Returns:
        `list[str]`:
            Requirement IDs of entries that failed validation.
            Empty list means the call was valid.
    """
    missing: list[str] = []
    req_ids_set = set(req_ids or [])
    for idx, item in enumerate(results or []):
        if not isinstance(item, dict):
            continue
        rid = item.get("id") or ""
        # v115-3a: id must be non-empty string AND (if req_ids provided)
        # must match expected IDs exactly — no sub-ids.
        bad_id = (
            not isinstance(rid, str)
            or not rid
            or (req_ids_set and rid not in req_ids_set)
        )
        owner = item.get("owner")
        af = item.get("affected_files")
        bad_owner = (
            not isinstance(owner, str)
            or owner not in {"backend", "frontend", "ui", "contract"}
        )
        bad_af = not (
            isinstance(af, list)
            and len(af) >= 1
            and all(isinstance(f, str) and f for f in af)
        )
        if bad_id or bad_owner or bad_af:
            missing.append(rid or f"<missing@{idx}>")
    return missing


# v108 T5: retry the submit_requirements LLM call when the response
# has per_requirement entries missing owner or affected_files.  Up
# to this many extra calls — then we log and accept whatever we got
# so acceptance doesn't block on a single stubborn LLM.
_MAX_REQ_FIELD_RETRIES = 3


def _chunk_ids(ids: list[str], chunk_size: int) -> list[list[str]]:
    """v117-D: split req_ids into chunks for batched per-req scoring calls.

    Args:
        ids (`list[str]`):
            The full list of requirement ids to split.
        chunk_size (`int`):
            Maximum number of ids per chunk.

    Returns:
        `list[list[str]]`:
            A list of chunks, each containing at most chunk_size ids.
    """
    return [ids[i:i + chunk_size] for i in range(0, len(ids), chunk_size)]


# ── v113-B/D: diagnostic UX cap helpers ────────────────────────────

def _parse_tool_history(history) -> dict[str, int]:
    """v113-D: count browser_* tool_uses from ClaudeRunner tool_history list.

    Args:
        history: ``list[dict]`` of {"name": tool, "desc": ..., ...} entries,
            or None.

    Returns:
        dict with keys ``click``, ``network``, ``fill``, ``snapshot``, ``console``.
    """
    counts = {"click": 0, "network": 0, "fill": 0, "snapshot": 0, "console": 0}
    if not history:
        return counts
    for entry in history:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or entry.get("tool") or "")
        # v113-A Task 1 fix: exact suffix match on MCP tool full name
        short = name.split("__")[-1] if name else ""
        if short == "browser_click":
            counts["click"] += 1
        elif short == "browser_network_requests":
            counts["network"] += 1
        elif short == "browser_fill_form":
            counts["fill"] += 1
        elif short in ("browser_take_screenshot", "browser_snapshot"):
            counts["snapshot"] += 1
        elif short == "browser_console_messages":
            counts["console"] += 1
    return counts


# P0: forced tool_use schema for distilling the free-form ux-validation
# prose report into a structured blocker verdict.  Replaces the
# ``_ux_has_blocking_issues`` substring scanner, which false-positived on
# reports that literally wrote "无 console error" (the substring "console
# error" matched) and crushed otherwise-healthy deliveries to ux=0.40.
# Every issue carries verbatim ``evidence`` so ``_anchor_ux_verdict`` can
# drop hallucinated issues whose evidence is not in the report (v153
# anchoring手法).  ``kind`` separates real product defects (clamp) from
# validator tool failures (annotate only — v106 T4a exemption).
_UX_VERDICT_TOOL = {
    "name": "ux_verdict",
    "description": (
        "Extract, from the free-form UX validation report, whether the "
        "delivery has user-visible blocking issues.  Do NOT invent issues: "
        "every issue's `evidence` MUST be a verbatim quote copied from the "
        "report text."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "blocking": {
                "type": "boolean",
                "description": (
                    "True only if at least one PRODUCT-side issue makes the "
                    "delivery unusable to an end user (blank/white page, "
                    "runtime crash, compile error, core feature missing / "
                    "not implemented, page unreachable).  Validator tool "
                    "failures (browser crashed, Playwright timeout, MCP "
                    "error) do NOT count as blocking."
                ),
            },
            "issues": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "page": {
                            "type": "string",
                            "description": (
                                "Page/route/flow where the issue appears "
                                "(e.g. '/login', '首页')."
                            ),
                        },
                        "symptom": {
                            "type": "string",
                            "description": (
                                "Short description of the observed problem."
                            ),
                        },
                        "kind": {
                            "type": "string",
                            "enum": ["product", "validator"],
                            "description": (
                                "'product' = a real user-visible defect in "
                                "the delivery. 'validator' = the UX validator "
                                "tool itself broke (browser crashed, "
                                "Playwright/MCP timeout, DNS refused)."
                            ),
                        },
                        "evidence": {
                            "type": "string",
                            "description": (
                                "A verbatim substring copied from the report "
                                "that proves this issue.  Must appear "
                                "character-for-character in the report."
                            ),
                        },
                    },
                    "required": ["page", "symptom", "kind", "evidence"],
                },
            },
            "pages_verified": {
                "type": "integer",
                "description": "Number of distinct pages/routes verified.",
            },
            "flows_passed": {
                "type": "integer",
                "description": "Number of interaction flows that passed.",
            },
            "score": {
                "type": "integer",
                "description": (
                    "Overall user-experience score for the delivery on a "
                    "0-100 scale, derived from the report: 90-100 = every "
                    "verified page/flow works with no user-visible defect; "
                    "60-89 = mostly usable with minor issues; 30-59 = major "
                    "features broken; 0-29 = blank/white page, crash, or "
                    "nothing usable.  Validator tool failures do NOT lower "
                    "this score."
                ),
            },
        },
        "required": ["blocking", "issues", "score"],
    },
}


def _coerce_ux_score(raw: Any) -> int | None:
    """Coerce a raw UX score into a clamped 0-100 integer.

    Accepts either a 0-100 scale number or a 0-1 fraction (values <= 1 are
    treated as fractions and scaled up).  Returns ``None`` when the value
    is missing or not numeric.

    Args:
        raw (`Any`):
            The candidate score (int/float/str) or ``None``.

    Returns:
        `int | None`:
            A clamped integer in ``[0, 100]``, or ``None`` when unusable.
    """
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        try:
            raw = float(raw)
        except ValueError:
            return None
    if not isinstance(raw, (int, float)):
        return None
    val = float(raw)
    if 0.0 < val <= 1.0:
        val *= 100.0
    return max(0, min(100, int(round(val))))


# Matches an explicit UX score rendered in a report, e.g.
# "用户体验 (得分: 85%)" or a bare "得分: 85%".  The prefixed form is
# tried first so the number that belongs to the UX section wins over any
# other "得分" mention.
_UX_SCORE_PREFIXED = re.compile(
    r"用户体验\s*[（(]\s*得分\s*[:：]\s*(\d{1,3})\s*%",
)
_UX_SCORE_BARE = re.compile(r"得分\s*[:：]\s*(\d{1,3})\s*%")


def _backfill_ux_score_from_report(report: str) -> int | None:
    """Recover a UX score from report prose when the dict lost it.

    Scans ``report`` for an explicit "用户体验 (得分: X%)" heading first,
    falling back to a bare "得分: X%" mention.  Returns the clamped 0-100
    integer or ``None`` when no score text is present.

    Args:
        report (`str`):
            Free-form UX/acceptance report text.

    Returns:
        `int | None`:
            The recovered score in ``[0, 100]``, or ``None``.
    """
    if not report:
        return None
    m = _UX_SCORE_PREFIXED.search(report) or _UX_SCORE_BARE.search(report)
    if not m:
        return None
    return _coerce_ux_score(int(m.group(1)))


_CANONICAL_REQ_IDS_FILE = "acceptance_req_canonical.json"


def _canonical_req_ids_path(shared_dir: str | None) -> str | None:
    """Return the canonical-req-id JSON path inside the shared dir.

    Args:
        shared_dir (`str | None`):
            The round's shared directory (``self._shared_dir``).

    Returns:
        `str | None`:
            Absolute path, or ``None`` when no usable shared dir.
    """
    if not shared_dir:
        return None
    return os.path.join(shared_dir, _CANONICAL_REQ_IDS_FILE)


def _load_canonical_req_ids(shared_dir: str | None) -> set[str] | None:
    """Load the persisted canonical requirement-id set, if any.

    Args:
        shared_dir (`str | None`):
            The round's shared directory.

    Returns:
        `set[str] | None`:
            The canonical id set, or ``None`` when no baseline exists yet
            (first round) or it could not be read.
    """
    path = _canonical_req_ids_path(shared_dir)
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, ValueError):
        return None
    ids = payload.get("req_ids") if isinstance(payload, dict) else None
    if not isinstance(ids, list):
        return None
    return {str(i) for i in ids}


def _write_canonical_req_ids(
    shared_dir: str | None, req_ids: list[str], round_num: int = 1,
) -> bool:
    """Persist the canonical requirement-id set for later rounds.

    Args:
        shared_dir (`str | None`):
            The round's shared directory.
        req_ids (`list[str]`):
            The requirement ids observed this (first) round.
        round_num (`int`, optional):
            The round that established the set (for audit).

    Returns:
        `bool`:
            ``True`` when the file was written.
    """
    path = _canonical_req_ids_path(shared_dir)
    if not path:
        return False
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(
                {"req_ids": list(req_ids), "captured_round": round_num},
                fh, ensure_ascii=False, indent=2,
            )
    except OSError as exc:
        logger.warning("[req-canonical] write failed: %s", exc)
        return False
    logger.info(
        "[req-canonical] wrote %d canonical req ids (round=%s)",
        len(req_ids), round_num,
    )
    return True


# v113-B cap factors by reason
_UX_CAP_FACTORS = {
    "verifier_incomplete": 1.0,   # no cap; caller should flag re-run
    "backend_drift":       0.7,
    "frontend_mock":       0.5,
    "frontend_fatal":      0.5,
    "mixed":               0.6,
    "none":                1.0,
}
_UX_CAP_FLOOR = 0.20


def _synthesize_per_req_fallback_impl(
    acceptance: dict,
    requirements: list,
) -> dict:
    """v114-1C: synthesize per_requirement dict when LLM tool_use failed.

    Args:
        acceptance (`dict`):
            Acceptance dict containing overall ``score`` and optional
            ``fatal_files`` list of file path strings.
        requirements (`list`):
            List of requirement dicts; each must have ``id`` key.

    Returns:
        `dict`:
            Dict keyed by req_id → {score, passed, reason, synthesized: True}.

    Rules:
    - Default each req's ``passed`` = (overall score >= 0.7)
    - Any req whose id appears as substring in any fatal_files path → failed
    - score mirrors overall (0-100 scale converted to match existing entries)
    - All entries flagged ``synthesized: True`` so downstream audit trails
      can distinguish LLM-provided vs fallback data.
    """
    if not isinstance(requirements, list):
        return {}
    overall = acceptance.get("score", 0.0)
    if not isinstance(overall, (int, float)):
        overall = 0.0
    default_passed = overall >= 0.7
    fatal_files = acceptance.get("fatal_files", []) or []
    if not isinstance(fatal_files, list):
        fatal_files = []
    # v114-1C fix: Use precise token-based matching to avoid substring false positives
    # e.g., req-2 should not match fatal paths containing req-22
    import re
    fatal_tokens = set()
    for f in fatal_files:
        if isinstance(f, str):
            # Split on non-alphanumeric to get token list (req-N parts)
            fatal_tokens.update(re.findall(r"[A-Za-z0-9_-]+", f))

    out: dict = {}
    for req in requirements:
        if not isinstance(req, dict):
            continue
        rid = req.get("id", "")
        if not rid:
            continue
        in_fatal = bool(rid) and rid in fatal_tokens
        passed = False if in_fatal else default_passed
        out[rid] = {
            "score": 0 if in_fatal else (100 if default_passed else 30),
            "passed": passed,
            "reason": (
                f"[v114-1C synthesized] fatal_files references {rid}"
                if in_fatal else
                f"[v114-1C synthesized] inferred from overall score "
                f"{overall:.2f}"
            ),
            "synthesized": True,
        }
    return out


# v114-1C: public alias — imported by tests and called at per_requirement
# empty-dump site inside _score_via_tool_call.
_synthesize_per_req_fallback = _synthesize_per_req_fallback_impl


def _parse_api_validation_stats(api_report: str) -> dict:
    """v114-2: parse api-validation ClaudeRunner text report into stats.

    Extracts HTTP status codes from patterns like:
    - ``"GET /api/foo → 200"``
    - ``"POST /api/bar → 500 Internal Server Error"``
    - ``"status 503"``
    - ``" 404 Not Found"``

    Args:
        api_report (`str`):
            raw text output from api-validation phase.

    Returns:
        `dict`:
            ``{"total": int, "errors_404_500": int, "status_codes": {code: count}}``.
    """
    import re
    from collections import Counter

    if not api_report:
        return {"total": 0, "errors_404_500": 0, "status_codes": {}}
    patterns = [
        r"API:\s*[A-Z]+\s+\S+\s*(?:→|->|=>)\s*(\d{3})",
        r"(?:→|->|=>)\s*\[?(\d{3})\]?",
        r"HTTP/\d(?:\.\d)?\s+(\d{3})",
        r"(?:status|状态码|返回)[:：\s]+\[?(\d{3})\]?",
        r"\|\s*(\d{3})\s*\|",
        r"\b(\d{3})\s+(?:OK|Not Found|Unauthorized|Forbidden|"
        r"Bad Request|Internal Server Error|Created|"
        r"No Content|Accepted)\b",
    ]
    claimed_spans: list[tuple[int, int]] = []
    codes: list[int] = []
    for pat in patterns:
        for m in re.finditer(pat, api_report):
            start, end = m.span(1)
            if any(s <= start < e for s, e in claimed_spans):
                continue
            try:
                c = int(m.group(1))
            except ValueError:
                continue
            if not 100 <= c <= 599:
                continue
            codes.append(c)
            claimed_spans.append((start, end))
    if not codes:
        return {"total": 0, "errors_404_500": 0, "status_codes": {}}
    total = len(codes)
    err_codes = {404, 500, 502, 503}
    errors = sum(1 for c in codes if c in err_codes)
    return {
        "total": total,
        "errors_404_500": errors,
        "status_codes": dict(Counter(codes)),
    }


def _parse_api_results_block(api_report: str) -> dict | None:
    """P1: parse the structured ``api_results`` fenced JSON block.

    The api-validation phase is instructed to append a fenced block::

        ```api_results
        [{"method": "GET", "url": "/api/health", "status": 200}, ...]
        ```

    listing the *actually observed* status of every endpoint it tested,
    plus the ``expected_status`` for that call.  When present, error
    counting is deterministic and **negative-test aware**: an endpoint is
    an error only when ``status != expected_status``, so intentional
    negative tests (DELETE a missing id → 404, invalid payload → 400/422)
    are NOT miscounted as failures.  This bypasses the regex scanner that
    over-counted narrative mentions such as "…返回了 500 Internal Server
    Error" as if they were endpoint results (see
    :func:`_parse_api_validation_stats`).

    Root cause (round d8f3c37a R3): the old ``status >= 400`` rule counted
    10 expected-4xx negative tests as errors → api_success_rate=0.5 and
    the "err>0 ⇒ never passed" gate could never clear whenever the agent
    did any negative testing.

    Matching rule (per entry):
    - ``expected_status`` present → error iff ``status`` does not match
      ``expected_status``.  A match is exact equality OR both codes in the
      2xx family (200/201/204 互换 tolerated).
    - ``expected_status`` absent → fall back to ``status >= 400`` = error
      (backward compatible with blocks that omit the field).

    Args:
        api_report (`str`):
            Raw api-validation report text.

    Returns:
        `dict | None`:
            ``{"total": int, "errors_404_500": int, "status_codes": {code: count}}``
            when a valid block is found, else ``None`` (caller falls back
            to the regex parser).  ``errors_404_500`` counts every entry
            whose observed status did not meet its expectation (the dict
            key is kept for downstream compatibility even though the
            semantics are now "expectation mismatches").
    """
    if not api_report:
        return None
    import re
    from collections import Counter

    # Chosen over a separate tool_use extraction call (P0-style) because
    # the api agent already reliably emits a machine block today (the
    # `### 状态码清单` list is parsed downstream); a JSON variant costs no
    # extra LLM round-trip and parses deterministically.
    m = re.search(
        r"```(?:api_results)\s*\n(.+?)```",
        api_report, re.DOTALL,
    )
    if not m:
        return None
    payload = m.group(1).strip()
    try:
        data = json.loads(payload)
    except (json.JSONDecodeError, ValueError):
        return None
    return _count_api_result_entries(data)


def _count_api_result_entries(data: Any) -> dict | None:
    """Count observed-vs-expected api results into deterministic stats.

    Shared by :func:`_parse_api_results_block` (fenced JSON) and the
    forced-tool_use extractor.  An entry is an error only when its
    observed ``status`` does not match ``expected_status`` (2xx family
    互换 tolerated); when ``expected_status`` is absent the legacy
    ``status >= 400`` rule applies.

    Args:
        data (`Any`):
            A list of ``{"status", "expected_status", ...}`` dicts.

    Returns:
        `dict | None`:
            ``{"total", "errors_404_500", "status_codes"}`` when at least
            one usable entry is present, else ``None``.
    """
    from collections import Counter

    if not isinstance(data, list):
        return None

    def _status_matches(observed: int, expected: int) -> bool:
        if observed == expected:
            return True
        # 2xx family互换: expected 200 vs observed 201/204 not an error.
        return 200 <= observed <= 299 and 200 <= expected <= 299

    codes: list[int] = []
    errors = 0
    for entry in data:
        if not isinstance(entry, dict):
            continue
        status = entry.get("status")
        try:
            code = int(status)
        except (TypeError, ValueError):
            continue
        if not 100 <= code <= 599:
            continue
        codes.append(code)
        expected_raw = entry.get("expected_status")
        expected: int | None
        try:
            expected = int(expected_raw)
        except (TypeError, ValueError):
            expected = None
        if expected is not None and 100 <= expected <= 599:
            if not _status_matches(code, expected):
                errors += 1
        elif code >= 400:
            # No usable expected_status → legacy rule.
            errors += 1
    if not codes:
        return None
    return {
        "total": len(codes),
        "errors_404_500": errors,
        "status_codes": dict(Counter(codes)),
    }


# Forced-tool_use schema for the api-validation second pass.  Mirrors the
# fenced ``api_results`` block but as a guaranteed structured output —
# qwen honours ``tool_choice`` only with ``thinking=disabled`` (see
# _extract_ux_verdict).
_API_RESULTS_TOOL = {
    "name": "api_results",
    "description": (
        "Extract every endpoint the api-validation report actually tested "
        "with curl, as observed-vs-expected status codes.  Do NOT invent "
        "endpoints and do NOT include status codes that only appear in "
        "narrative prose (e.g. '修复了那个 500') — only genuine curl "
        "results."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "endpoints": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "method": {
                            "type": "string",
                            "description": "HTTP method, e.g. GET/POST.",
                        },
                        "path": {
                            "type": "string",
                            "description": (
                                "Endpoint path or URL, e.g. /api/health."
                            ),
                        },
                        "status": {
                            "type": "integer",
                            "description": "Observed HTTP status code.",
                        },
                        "expected_status": {
                            "type": "integer",
                            "description": (
                                "Expected status for this call: the 2xx "
                                "for positive tests, or the intended 4xx "
                                "for negative tests (missing id → 404, bad "
                                "payload → 400/422, no token → 401)."
                            ),
                        },
                    },
                    "required": [
                        "method", "path", "status", "expected_status",
                    ],
                },
            },
        },
        "required": ["endpoints"],
    },
}


def _classify_ux_failure(
    acceptance: dict,
    ux_tool_history,
    api_validation_stats: dict,
) -> tuple[str, bool]:
    """v113-B: classify UX low-score root cause with LLM + programmatic verification.

    Programmatic rules (override LLM when they conflict):
    - transcript shows clicks>=5 AND network>=3 AND fill>=3 → NOT verifier_incomplete
      (override to backend_drift if api errors high, else frontend_fatal)
    - transcript shows clicks<5 OR network<3 → verifier_incomplete
      (regardless of what LLM said)
    - api_validation 404/500 rate > 30% AND transcript adequate → backend_drift

    Returns:
        (final_reason, llm_was_accurate)
    """
    llm_reason = str(acceptance.get("ux_failure_reason") or "none")
    counts = _parse_tool_history(ux_tool_history)
    adequate_interaction = (
        counts["click"] >= 5
        and counts["network"] >= 3
        and counts["fill"] >= 3
    )
    insufficient_interaction = (
        counts["click"] < 5
        or counts["network"] < 3
    )
    api_total = max(1, int(api_validation_stats.get("total", 0)))
    api_err = int(api_validation_stats.get("errors_404_500", 0))
    backend_bad = (api_err / api_total) > 0.3 if api_total > 0 else False

    # Programmatic override 1: transcript proves insufficient interaction
    if insufficient_interaction:
        programmatic = "verifier_incomplete"
    # Override 2: interaction ok but backend broken
    elif adequate_interaction and backend_bad:
        programmatic = "backend_drift"
    # Override 3: interaction ok, backend ok → must be frontend issue
    elif adequate_interaction and not backend_bad:
        # Can't distinguish mock vs fatal without more data — trust LLM
        if llm_reason in ("frontend_mock", "frontend_fatal", "mixed"):
            return llm_reason, True
        programmatic = "frontend_fatal"  # default when LLM vague
    else:
        # No strong programmatic signal → accept LLM
        return llm_reason, True

    verified = (programmatic == llm_reason)
    return programmatic, verified


def _apply_diagnostic_cap(
    acceptance: dict,
    raw_score: float,
    reason: str,
) -> tuple[float, str]:
    """v113-B: apply factor by reason with hard floor 0.20.

    Returns ``(final_score, log_str)``.
    """
    factor = _UX_CAP_FACTORS.get(reason, 1.0)
    capped = raw_score * factor
    final = max(_UX_CAP_FLOOR, min(capped, raw_score))
    log = (
        f"v113 diagnostic cap reason={reason} factor={factor} "
        f"raw={raw_score:.2f} final={final:.2f}"
    )
    return final, log


class _PlaceholderResponse(str):
    """String subclass marking a locally synthesized placeholder answer.

    ``_ask_agent`` returns an instance of this class (instead of a plain
    ``str``) when the queried agent emitted no final text after retry
    (qwen drift) and the placeholder text was fabricated locally.
    Downstream consumers keep treating it as a regular string; the
    roundtable loop uses ``isinstance`` to recognise it explicitly
    rather than sniffing string prefixes or lengths.
    """


# Marker the write-isolation protocol mandates for temp records created
# during api-validation write tests (see _run_api_validation prompt).
# Doubles as a deterministic fingerprint for acceptance residue.
ACCTEST_MARKER = "__acctest__"


def _unrestored_writes(writes: Any) -> list[dict]:
    """Return ledger entries for mutating requests not marked restored.

    Args:
        writes (`Any`):
            Parsed acceptance-writes ledger; expected to be a list of
            dicts each carrying a ``restored`` flag.  Non-list input
            and non-dict entries are ignored.

    Returns:
        `list[dict]`:
            Entries whose ``restored`` flag is not ``True``.  A missing
            flag counts as unrestored — the ledger writer failed to
            confirm restoration, so the write must be assumed dirty.
    """
    if not isinstance(writes, list):
        return []
    return [
        w for w in writes
        if isinstance(w, dict) and w.get("restored", False) is not True
    ]


def _filter_acceptance_induced_issues(
    issues: Any, writes: Any,
) -> tuple[list, list]:
    """Split UX issues into genuine vs acceptance-induced ones.

    The api-validation phase may mutate existing records via write
    tests (PUT/PATCH/DELETE) and fail to restore them; the next UX pass
    then trips over the damaged record and reports a defect the
    delivery never had.  An issue is *acceptance-induced* when some
    unrestored ledger entry contributes a token (length >= 4,
    case-insensitive) — drawn from the last URL path segment or the
    ``resource`` field — that appears in the issue's ``evidence`` or
    ``symptom`` text.

    Issues mentioning the ``__acctest__`` temp-record marker are always
    acceptance-induced, ledger or no ledger — the marker only exists
    because the write-isolation protocol injected it, and an abnormally
    terminated api-validation leaves such residue behind without ever
    writing the ledger.

    All other field access is tolerant: non-dict issues/writes and
    missing fields never raise, they simply cannot match (and thus stay
    genuine — no exemption without evidence).

    Args:
        issues (`Any`):
            ``ux_verdict["issues"]`` — expected list of issue dicts
            with ``evidence`` / ``symptom`` text fields.
        writes (`Any`):
            Parsed ``acceptance_writes.json`` ledger (list of dicts
            with ``method`` / ``url`` / ``resource`` / ``restored``).

    Returns:
        `tuple[list, list]`:
            ``(genuine, induced)`` — issues kept for scoring vs issues
            attributed to unrestored acceptance writes.
    """
    issue_list = issues if isinstance(issues, list) else []
    # The __acctest__ marker only ever originates from the write-
    # isolation protocol's temp records, so it identifies acceptance
    # residue even when the ledger is missing (e.g. api-validation was
    # circuit-breaker-killed before it could clean up and write the
    # ledger — observed in round 3e06585f).
    tokens: set[str] = {ACCTEST_MARKER}
    for w in _unrestored_writes(writes):
        url = str(w.get("url") or "")
        path = url.split("?", 1)[0].split("#", 1)[0]
        segment = path.rstrip("/").rsplit("/", 1)[-1]
        for source in (segment, str(w.get("resource") or "")):
            source = source.strip()
            if len(source) >= 4:
                tokens.add(source.lower())
            for tok in re.split(r"[^0-9A-Za-z_]+", source):
                if len(tok) >= 4:
                    tokens.add(tok.lower())

    genuine: list = []
    induced: list = []
    for issue in issue_list:
        if not isinstance(issue, dict):
            genuine.append(issue)
            continue
        text = " ".join(
            str(issue.get(k) or "") for k in ("evidence", "symptom")
        ).lower()
        if text.strip() and any(tok in text for tok in tokens):
            induced.append(issue)
        else:
            genuine.append(issue)
    return genuine, induced


def _should_short_circuit_roundtable(
    participating_agents: Any,
    attempted_agents: Any,
    real_response_count: int,
) -> bool:
    """Decide whether the acceptance roundtable should stop interviewing.

    When every participating agent has completed at least one interview
    attempt and not a single real (non-placeholder, non-error) answer
    came back, the drift is state-correlated and further interviews
    only burn wall-clock time — skip the rest and proceed straight to
    summarisation, which already handles placeholder answers.

    Args:
        participating_agents (`Any`):
            Iterable of agent ids scheduled for interviews.
        attempted_agents (`Any`):
            Iterable of agent ids with >= 1 completed interview attempt.
        real_response_count (`int`):
            Number of real responses received so far across all agents.

    Returns:
        `bool`:
            True when all participants have been attempted and produced
            zero real responses; False otherwise (including when there
            are no participants at all).
    """
    participating = set(participating_agents or ())
    attempted = set(attempted_agents or ())
    if not participating:
        return False
    return participating <= attempted and int(real_response_count or 0) == 0


def _format_precheck_hints(
    drift: list | None,
    api_errs: list | None,
    env_issues: list | None = None,
) -> str:
    """Build a prompt-appendable block from v108 T3 drift stash,
    v108.1 api_unreachable stash, and v110 env_issues stash.

    Returns empty string when all inputs are empty or None. Caps each
    list at 20 entries to avoid blowing the LLM context window when
    PreCheck surfaces many signals.

    Args:
        drift (``list | None``):
            ``self._pending_precheck_drift`` from the orchestrator —
            each entry is a dict with at least a ``message`` key.
        api_errs (``list | None``):
            ``self._pending_precheck_api_errors`` — same shape as drift.
        env_issues (``list | None``, optional):
            ``self._pending_precheck_env_issues`` (v110) — residual
            port_unreachable / port_drifted / health_unreachable
            issues that micro-fix could not resolve.  Same shape
            (dict with ``message``).  Previously these triggered an
            env_failed early exit; v110 surfaces them as LLM hints
            instead so the Acceptance layer can emit targeted
            action_items rather than a 0-score dead end.

    Returns:
        ``str``:
            Appendable Chinese block ready to concatenate to the LLM
            scoring prompt, or ``""`` if there's nothing to add.
    """
    drift = drift or []
    api_errs = api_errs or []
    env_issues = env_issues or []
    if not drift and not api_errs and not env_issues:
        return ""
    lines: list[str] = [
        "",
        "## PreCheck 已知信号（评分必须参考，不是可选提示）",
    ]
    if drift:
        lines.append("### 前端 fetch 未声明（contract drift）:")
        for d in drift[:20]:
            msg = (
                d.get("message") if isinstance(d, dict) else None
            ) or (
                ", ".join(f"{k}={v}" for k, v in d.items())
                if isinstance(d, dict) else str(d)
            )
            lines.append(f"- {msg}")
    if api_errs:
        lines.append("### 后端路由返回错误（api_unreachable）:")
        for e in api_errs[:20]:
            msg = (
                e.get("message") if isinstance(e, dict) else None
            ) or (
                ", ".join(f"{k}={v}" for k, v in e.items())
                if isinstance(e, dict) else str(e)
            )
            lines.append(f"- {msg}")
    if env_issues:
        lines.append("### 环境问题（PreCheck 拦截）:")
        for ev in env_issues[:20]:
            msg = (
                ev.get("message") if isinstance(ev, dict) else None
            ) or (
                ", ".join(f"{k}={v}" for k, v in ev.items())
                if isinstance(ev, dict) else str(ev)
            )
            lines.append(f"- {msg}")

    # v110 fix-2: branch scoring directive by hint type so we never
    # emit the self-contradicting "这些是 code 层 bug 不是环境问题"
    # trailer underneath an "### 环境问题" heading.
    has_env = bool(env_issues)
    has_code = bool(drift) or bool(api_errs)
    if has_env and has_code:
        lines.append("")
        lines.append("### 评分要求")
        lines.append(
            "- 环境问题（服务不可达 / health 端点 4xx）：相关 "
            "requirement 必须标记为 failed（不是 partial）。服务跑"
            "不起来不能靠 code review 给 partial 分。",
        )
        lines.append(
            "- code 层 bug（drift / 路由错误）：对应 requirement "
            "标记为 failed，在 action_items 里生成具体修复任务。",
        )
    elif has_env:
        lines.append("")
        lines.append("### 评分要求")
        lines.append(
            "服务不可达是环境问题——相关 requirement 必须标记为 "
            "failed（不是 partial）。不要因为无法实际验证就给 "
            "partial 分；未能运行的功能视同未完成。在 action_items "
            "里要求对应 agent 重启服务并 curl 验证。",
        )
    elif has_code:
        lines.append("")
        lines.append(
            "这些是 code 层 bug 不是环境问题。对应的 requirement "
            "必须在 submit_requirements 里标记为 failed（不是 "
            "partial），并在 action_items 里生成具体修复任务。",
        )
    # else: no hints → no trailer at all (unreachable — early return
    # at top guarded against all-empty already).
    return "\n".join(lines)


def _route_action_item(
    rdata: dict,
    ownership_map: dict[str, str],
    active_agents: list,
) -> dict:
    """Route a single action item to exactly one agent *or* mark it
    collaborative for Manager R2 decomposition.

    This is the v108 T7 replacement for the legacy "dump multi-owner
    items into a fullstack bucket" behaviour.  The prior approach meant
    nobody actually picked up shared issues (fix-round dispatcher
    ignored the ``fullstack`` key) and splitting multi-owner items into
    N independent sub-items risked a half-done state (one side fixes,
    the other doesn't, delivery still broken).

    Routing:

    - Exactly 1 owner resolved → add ``owner_agent`` field, single-
      owner handling downstream (fix-round dispatcher routes to that
      agent's action-items list).
    - 2+ owners resolved → keep as a single item but mark
      ``collaborative: True`` + ``involved_agents: [...]``.  The R2
      Manager synthesis prompt (in container_orchestrator) tells
      Manager to pick a leader + emit follower sub-tasks with
      ``fine_dep`` ordering so followers wait for leader.

    Args:
        rdata (`dict`):
            The raw action-item row (or per-requirement failure)
            carrying optional ``affected_files`` + ``owner`` fields.
        ownership_map (`dict[str, str]`):
            File-path / prefix → agent_id map (as used by
            ``_resolve_owners``).
        active_agents (`list`):
            Either ``list[str]`` of agent ids or ``list[dict]`` with
            ``agent_id`` + ``role`` keys.

    Returns:
        `dict`:
            A **single** dict (never a list).  Either carries
            ``owner_agent`` (single-owner case) or ``collaborative`` +
            ``involved_agents`` (multi-owner case).
    """
    owners = _resolve_owners(rdata, ownership_map, active_agents)
    if len(owners) == 1:
        return {**rdata, "owner_agent": owners[0]}
    return {
        **rdata,
        "collaborative": True,
        "involved_agents": sorted(owners),
    }


def _resolve_owner_for_req_data(
    rdata: dict,
    ownership_map: dict[str, list[str]],
) -> str | None:
    """Return agent_id from rdata.owner enum via ownership_map.

    .. deprecated:: v108 T6
        Prefer :func:`_resolve_owners` which returns
        ``list[str]`` and never falls back to ``"fullstack"``.
        This wrapper is kept for the legacy roundtable call-site
        (``_acceptance_roundtable``) which expects a single
        ``str | None`` return type keyed by repo name.
    """
    if not isinstance(rdata, dict):
        return None
    owner = rdata.get("owner")
    if not isinstance(owner, str) or not owner:
        return None
    repo_name = _OWNER_ROLE_TO_REPO.get(owner)
    if not repo_name:
        return None  # fullstack / shared_contract / unknown
    owners = ownership_map.get(repo_name) or []
    return owners[0] if owners else None


# v103 #4: extract API paths + file names from action_item detail
# text so _revert_regressed_req_files can target precisely.  Regex
# mirrors the one in container_orchestrator._revert_regressed_req_files
# but operates on cleaner action_item detail strings.
_AF_PATH_RE = re.compile(r"/[\w\-]+(?:/[\w\-]+)+")
_AF_FILE_RE = re.compile(
    r"[\w\-/.]+\.(?:py|ts|tsx|js|jsx|vue|mjs|cjs|java|kt|go|rs)",
)


def _extract_affected_files(detail: str) -> list[str]:
    """Return unique URL paths + file names mentioned in detail.

    Used to stamp action_items so the regression-revert logic can
    find target files without needing generic per_req.reason text.
    """
    if not detail:
        return []
    seen: list[str] = []
    added: set[str] = set()
    for hit in _AF_PATH_RE.findall(detail):
        if hit not in added:
            added.add(hit)
            seen.append(hit)
    for hit in _AF_FILE_RE.findall(detail):
        if hit not in added:
            added.add(hit)
            seen.append(hit)
    return seen


# v105 P1.5: chunk-idle guard for streaming LLM responses.  Wraps
# an async iterator; if more than idle_limit seconds pass between
# successive chunks, raises LLMStreamStalled.  Upstream catches
# this and retries the call.

class LLMStreamStalled(Exception):
    """Raised when LLM stream yields no new chunk within idle_limit."""


async def _iter_with_chunk_idle_guard(aiter, idle_limit: float = 60.0):
    """Yield from aiter, raising LLMStreamStalled if inter-chunk gap
    exceeds idle_limit seconds.  Empty iterators complete normally.
    """
    while True:
        try:
            chunk = await asyncio.wait_for(
                aiter.__anext__(), timeout=idle_limit,
            )
        except StopAsyncIteration:
            return
        except asyncio.TimeoutError as exc:
            raise LLMStreamStalled(
                f"no chunk for >{idle_limit}s"
            ) from exc
        yield chunk


# -----------------------------------------------------------------------
# Regression marking for rework feedback
# -----------------------------------------------------------------------

# Prefix stamped onto rework feedback items whose requirement passed in
# the previous round but fails in the current one — the rework agent
# must be able to tell "regression I (likely) introduced last round"
# apart from "defect that was never fixed".
_REGRESSION_FEEDBACK_PREFIX = (
    "⚠️ 回归(上一轮已通过,本轮被改坏——大概率由上轮修复引入,"
    "优先排查上轮改动): "
)


def _mark_regressions(
    prev_per_req: Any,
    curr_per_req: Any,
) -> set[str]:
    """Identify requirements that regressed between two acceptance rounds.

    A requirement counts as a regression when it passed in the previous
    round (``passed`` truthy, or numeric ``score`` >= 0.9 — percentage
    scores > 1 are normalised by /100 first) and is failing in the
    current round (entry present with ``passed`` falsy).  Requirements
    missing from the current round are ignored: they produce no feedback
    item, so there is nothing to mark.

    Args:
        prev_per_req (`Any`):
            Previous round per_requirement mapping (req_id → entry
            dict).  ``None`` / non-dict input yields an empty set.
        curr_per_req (`Any`):
            Current round per_requirement mapping (req_id → entry
            dict).  ``None`` / non-dict input yields an empty set.

    Returns:
        `set[str]`:
            Req ids that were passing in the previous round and are
            failing in the current one.
    """
    if not isinstance(prev_per_req, dict) or not isinstance(
        curr_per_req, dict,
    ):
        return set()
    regressed: set[str] = set()
    for rid, prev in prev_per_req.items():
        if not isinstance(prev, dict):
            continue
        prev_score = prev.get("score")
        if isinstance(prev_score, (int, float)) and prev_score > 1:
            prev_score = prev_score / 100.0
        prev_passed = bool(prev.get("passed")) or (
            isinstance(prev_score, (int, float)) and prev_score >= 0.9
        )
        if not prev_passed:
            continue
        curr = curr_per_req.get(rid)
        if not isinstance(curr, dict):
            continue
        if not curr.get("passed", True):
            regressed.add(str(rid))
    return regressed


def _prioritize_regression_feedback(
    failed_items: list[tuple[str, str]],
    regressed: set[str] | None,
) -> list[str]:
    """Prefix regression feedback items and move them to the front.

    Args:
        failed_items (`list[tuple[str, str]]`):
            ``(req_id, feedback_text)`` pairs for failed requirements,
            in their original order.
        regressed (`set[str] | None`):
            Req ids flagged by :func:`_mark_regressions`.  ``None`` is
            treated as empty.

    Returns:
        `list[str]`:
            Feedback texts; regression items carry
            ``_REGRESSION_FEEDBACK_PREFIX`` and precede all other items
            (relative order preserved within each group).
    """
    regressed = regressed or set()
    front: list[str] = []
    rest: list[str] = []
    for rid, text in failed_items:
        if rid in regressed:
            front.append(_REGRESSION_FEEDBACK_PREFIX + text)
        else:
            rest.append(text)
    return front + rest


# -----------------------------------------------------------------------
# Material identity audit directive (references/_index.md)
# -----------------------------------------------------------------------

# Entry line in references/_index.md: "- **{name}** (...)".
_MATERIAL_ENTRY_RE = re.compile(r"^\s*-\s+\*\*(.+?)\*\*")
_MACHINE_READABLE_RE = re.compile(
    r"machine_readable:\s*(yes|no)\b", re.IGNORECASE,
)


def _build_material_audit_directive(index_content: str) -> str:
    """Build the identity-audit acceptance directive from ``_index.md``.

    Parses user-material entry lines (``- **name** ...``), splitting
    them into machine-readable (``machine_readable: yes`` or no
    annotation — legacy format) and non-machine-readable
    (``machine_readable: no``) groups.  When the legacy
    ``## User-Uploaded Files`` section header is present, only entries
    inside that section count; otherwise only lines carrying an
    explicit ``machine_readable`` annotation count (so prototype /
    design entries never pollute the audit).

    A deterministic sample of ``K = min(5, N)`` machine-readable entry
    names (sorted, first K — reproducible across runs, no randomness)
    is embedded in the directive so the acceptance LLM must verify a
    one-to-one identity mapping instead of a vague "fulfills
    requirements" check.  Non-machine-readable entries are explicitly
    downgraded to a reference check and must never be silently marked
    as verified.

    Args:
        index_content (`str`):
            Raw text of ``references/_index.md``.

    Returns:
        `str`:
            Chinese audit directive block, or ``""`` when the index
            contains no user-material entries (or input is not a str).
    """
    if not isinstance(index_content, str) or not index_content.strip():
        return ""

    lines = index_content.splitlines()
    section_scoped = any(
        line.strip().startswith("## User-Uploaded Files")
        for line in lines
    )

    readable: list[str] = []
    unreadable: list[str] = []
    in_section = not section_scoped
    for line in lines:
        stripped = line.strip()
        if section_scoped and stripped.startswith("## "):
            in_section = stripped.startswith("## User-Uploaded Files")
            continue
        if not in_section:
            continue
        m = _MATERIAL_ENTRY_RE.match(line)
        if not m:
            continue
        anno = _MACHINE_READABLE_RE.search(line)
        if not section_scoped and anno is None:
            # No section header to scope by — only explicitly
            # annotated lines are trustworthy material entries.
            continue
        if anno is not None and anno.group(1).lower() == "no":
            unreadable.append(m.group(1).strip())
        else:
            readable.append(m.group(1).strip())

    n, m_cnt = len(readable), len(unreadable)
    if n == 0 and m_cnt == 0:
        return ""

    sample = sorted(readable)[: min(5, n)]
    parts: list[str] = [
        "## 素材身份对账判据\n",
        f"- 用户素材清单共 {n} 项可机读条目(另有 {m_cnt} 项不可机读)。"
        "交付的内容数据必须以该清单为唯一事实源:数量一致、条目一一对应。",
    ]
    if sample:
        parts.append(
            f"- 抽样核对以下 {len(sample)} 项,交付内容数据中必须存在"
            "对应记录(名称/标识可辨认对应关系): "
            + "、".join(sample)
            + "。任何一项无对应、或交付中出现清单外的虚构条目替代清单"
            "条目 → 对应需求直接 fail。"
        )
    if m_cnt > 0:
        parts.append(
            "- 不可机读条目降级为引用检查:确认交付中实际使用/包含了该"
            "文件;无法核验内容的项不得标记为已验证通过,应在报告中注明"
            "'需人工确认'。"
        )
    return "\n".join(parts) + "\n"


# -----------------------------------------------------------------------
# AcceptanceValidator
# -----------------------------------------------------------------------

class AcceptanceValidator:
    """Run two-phase acceptance validation inside the container.

    Args:
        config: Orchestrator config dict.
        workspace: WorkspaceManager instance.
        sse: ContainerSSEBridge for SSE events.
        task_board: ProjectTaskBoard for requirement context.
        requirement: Original user requirement text.
        shared_dir: Shared directory path for reference materials.
    """

    _ACCEPT_NODE = "accept-main"
    _ACCEPT_AGENT = "验收验证"

    def __init__(
        self,
        *,
        config: dict[str, Any],
        workspace: "WorkspaceManager",
        sse: "SSEBridge",
        task_board: Any,
        requirement: str,
        shared_dir: str = "",
        service_url: str | None = None,
        all_service_urls: list[dict] | None = None,
        raw_manifests: list[dict] | None = None,
        agent_instances: dict[str, Any] | None = None,
        executor: Any | None = None,
        consensus: dict | None = None,
        current_inner_round: int = 1,
    ) -> None:
        self.config = config
        self.execution_round_id = str(config.get("execution_round_id", ""))
        self.workspace = workspace
        self.sse = sse
        self.task_board = task_board
        self.requirement = requirement
        self._shared_dir = shared_dir
        self._service_url = service_url
        self._all_service_urls = all_service_urls or []
        self._raw_manifests = raw_manifests or []
        self._agent_instances = agent_instances or {}
        self._executor = executor
        # v104 #1-A: consensus carries repos[].agents used by
        # _acceptance_roundtable's file-ownership fallback.  Defaults
        # to {} so the fallback is a no-op if caller omits it.
        self._consensus = consensus or {}
        self.current_inner_round = current_inner_round
        self._readonly_active = False
        # v113-B: stash for diagnostic UX cap
        self._ux_validation_usage: dict = {}
        self._ux_tool_history: list[dict] = []
        self._last_api_validation_stats: dict = {}
        # v113-D: UX failure streak tracking (keyed by reason)
        self._ux_failure_streak: dict[str, int] = {}
        self._last_raw_ux_score: float = 0.0
        # Previous round's per_requirement results.  The validator is
        # re-instantiated every round, so cross-round persistence lives
        # in config["_prev_acceptance_per_req"] (written back by the
        # orchestrator's retry path); the instance attribute is updated
        # again at the end of run() for same-instance consumers.  Used
        # to mark regression feedback (see _mark_regressions).
        _prev = config.get("_prev_acceptance_per_req")
        self._prev_per_requirement: dict[str, Any] = (
            _prev if isinstance(_prev, dict) else {}
        )

    # ------------------------------------------------------------------
    # v113-D: UX failure streak handling
    # ------------------------------------------------------------------
    def _update_ux_failure_streak(
        self,
        acceptance: dict,
        reason: str,
        raw_score: float,
    ) -> None:
        """Track UX failure streak and upgrade to frontend_fatal after 2 rounds.

        Reset the streak when raw UX score improves; otherwise accumulate per
        reason.  Two consecutive rounds of ``verifier_incomplete`` without raw
        improvement trigger an upgrade to ``frontend_fatal`` and apply the 0.5
        diagnostic cap.  Prevents the LLM from perpetually hiding behind
        ``verifier_incomplete`` to dodge the score cap.

        Args:
            acceptance (`dict`):
                The acceptance dict to mutate in place (``ux_failure_reason``,
                ``score``, ``ux_streak_upgraded``).
            reason (`str`):
                The currently classified UX failure reason.
            raw_score (`float`):
                The raw overall score before any diagnostic cap.
        """
        # reset streaks when raw score improves (even marginally)
        if raw_score <= self._last_raw_ux_score + 0.01:
            self._ux_failure_streak[reason] = (
                self._ux_failure_streak.get(reason, 0) + 1
            )
        else:
            self._ux_failure_streak = {}  # raw improved → reset all streaks
        self._last_raw_ux_score = raw_score

        if (
            self._ux_failure_streak.get(reason, 0) >= 2
            and reason == "verifier_incomplete"
        ):
            logger.warning(
                "[v113-D] Streak limit: 2 rounds of verifier_incomplete "
                "without raw improvement — upgrading to frontend_fatal",
            )
            acceptance["ux_failure_reason"] = "frontend_fatal"
            _upgrade_score, _ = _apply_diagnostic_cap(
                acceptance, raw_score, "frontend_fatal",
            )
            acceptance["score"] = _upgrade_score
            acceptance["ux_streak_upgraded"] = True
            self._ux_failure_streak = {}  # reset after upgrade action

    def _load_acceptance_writes(self) -> list[dict]:
        """Load the acceptance-writes ledger produced by api-validation.

        The api-validation prompt (see :meth:`_run_api_validation`)
        requires the validator to record every mutating request into
        ``{shared_dir}/acceptance_writes.json``.  A missing or corrupt
        ledger yields ``[]`` — downstream treats that as "no exemption
        evidence" and never raises.

        Returns:
            `list[dict]`:
                Ledger entries (dict entries only), or ``[]``.
        """
        shared = getattr(self, "_shared_dir", None) or "/workspace/shared"
        path = os.path.join(shared, "acceptance_writes.json")
        try:
            with open(path, encoding="utf-8") as f:
                loaded = json.load(f)
        except (OSError, ValueError):
            return []
        if not isinstance(loaded, list):
            return []
        return [w for w in loaded if isinstance(w, dict)]

    # ------------------------------------------------------------------
    # Workspace read-only protection
    # ------------------------------------------------------------------

    # Directories that must stay writable at runtime (e.g. JSON-file
    # databases, upload targets, log sinks).  Matching is by directory
    # *name* anywhere in the path — generic, not project-specific.
    _RUNTIME_WRITABLE_DIRS = frozenset({
        "data", "db", "logs", "tmp", "uploads",
        "storage", ".cache", "sessions",
    })

    def _make_workspace_readonly(self) -> None:
        """Remove write permission from workspace files (OS-level).

        This is the only reliable way to prevent the LLM from modifying
        code during acceptance — ``disallowed_tools`` and prompt rules
        can be bypassed via Bash (sed, echo >, etc.).

        Directories listed in ``_RUNTIME_WRITABLE_DIRS`` are preserved
        so that running services can write data files during testing.
        """
        repo_dir = self.workspace.repo_dir
        logger.info(
            "[v117-A1] Workspace readonly start: repo_dir=%s", repo_dir
        )
        if not repo_dir or not os.path.isdir(repo_dir):
            return

        # Create a writable scratch area for acceptance tools
        scratch = os.path.join(repo_dir, ".acceptance_scratch")
        os.makedirs(scratch, exist_ok=True)

        _skip_dirs = {".git", ".acceptance_scratch", "node_modules"}

        for root, dirs, files in os.walk(repo_dir):
            rel = os.path.relpath(root, repo_dir)
            # Skip scratch and .git
            if rel == ".acceptance_scratch" or rel.startswith(
                ".acceptance_scratch" + os.sep
            ):
                continue
            if "/.git" in root or root.endswith("/.git") or rel == ".git" or rel.startswith(".git" + os.sep):
                continue
            # Skip runtime-writable directories (by any path component)
            parts = set(rel.replace(os.sep, "/").split("/"))
            if parts & self._RUNTIME_WRITABLE_DIRS:
                continue

            for fname in files:
                fpath = os.path.join(root, fname)
                try:
                    st = os.stat(fpath)
                    os.chmod(fpath, st.st_mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)
                except OSError:
                    pass

            for dname in dirs:
                if dname in _skip_dirs or dname in self._RUNTIME_WRITABLE_DIRS:
                    continue
                dpath = os.path.join(root, dname)
                try:
                    st = os.stat(dpath)
                    os.chmod(dpath, st.st_mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)
                except OSError:
                    pass

        self._readonly_active = True
        logger.info("Workspace set to read-only: %s", repo_dir)

    def _restore_workspace_writable(self) -> None:
        """Restore write permissions after acceptance completes."""
        if not self._readonly_active:
            return
        repo_dir = self.workspace.repo_dir
        if not repo_dir or not os.path.isdir(repo_dir):
            return

        for root, dirs, files in os.walk(repo_dir):
            rel = os.path.relpath(root, repo_dir)
            if rel == ".acceptance_scratch" or rel.startswith(
                ".acceptance_scratch" + os.sep
            ):
                continue
            if "/.git" in root or root.endswith("/.git") or rel == ".git" or rel.startswith(".git" + os.sep):
                continue

            for dname in dirs:
                if dname in (".git", ".acceptance_scratch", "node_modules"):
                    continue
                dpath = os.path.join(root, dname)
                try:
                    os.chmod(dpath, os.stat(dpath).st_mode | stat.S_IWUSR)
                except OSError:
                    pass

            for fname in files:
                fpath = os.path.join(root, fname)
                try:
                    os.chmod(fpath, os.stat(fpath).st_mode | stat.S_IWUSR)
                except OSError:
                    pass

        # Clean up scratch dir
        scratch = os.path.join(repo_dir, ".acceptance_scratch")
        if os.path.isdir(scratch):
            import shutil
            shutil.rmtree(scratch, ignore_errors=True)

        self._readonly_active = False
        logger.info("Workspace write permissions restored: %s", repo_dir)

    # ------------------------------------------------------------------
    # Service pre-check
    # ------------------------------------------------------------------

    async def _verify_service_alive(self) -> str | None:
        """Pre-check that ``_service_url`` is actually reachable.

        Tries multiple paths (/, /health, /api/health) because the
        root path may return 404 while health endpoints respond fine.

        Returns:
            Curl output proving the service responds, or None if
            unreachable / no service URL configured.
        """
        if not self._service_url:
            return None

        base = self._service_url.rstrip("/")
        paths_to_try = ["", "/health", "/api/health", "/api"]

        for path in paths_to_try:
            url = f"{base}{path}" if path else base
            try:
                proc = await asyncio.create_subprocess_exec(
                    "curl", "-s", "--max-time", "5", "-o", "/dev/null",
                    "-w", "%{http_code}", url,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout, _ = await asyncio.wait_for(
                    proc.communicate(), timeout=10,
                )
                status_code = stdout.decode().strip()
                if status_code and status_code[0] in ("2", "3"):
                    # Got a successful response — fetch body from root
                    proc2 = await asyncio.create_subprocess_exec(
                        "curl", "-s", "--max-time", "5", base,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    body_out, _ = await asyncio.wait_for(
                        proc2.communicate(), timeout=10,
                    )
                    body = body_out.decode("utf-8", errors="replace")[:500]
                    logger.info(
                        "Service alive at %s (verified via %s, status=%s)",
                        base, url, status_code,
                    )
                    return body or f"Service responded with {status_code}"
            except Exception:
                continue

        logger.warning("Service at %s not reachable on any path", base)
        return None

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    async def run(self, llm_config: dict) -> dict[str, Any]:
        """Run two-phase acceptance: preparation then validation.

        CLI phases use the sandbox model.  Scoring uses the
        acceptance-specific model via OpenAI-compatible function calling.

        Args:
            llm_config: LLM configuration dict.

        Returns:
            Dict with keys: status, score, checks, recommendations,
            per_requirement, report_s3_key.
        """
        skip = self.config.get("skip_acceptance", False)
        if skip:
            return {"status": "skipped", "score": 1.0, "recommendations": []}

        if hasattr(self.workspace, "list_files"):
            files = self.workspace.list_files(self.workspace.repo_dir)
        else:
            files = self.workspace.list_merged_files()
        if not files:
            return {
                "status": "failed",
                "score": 0,
                "recommendations": [
                    "Delivery directory is empty — agent code was not "
                    "pushed to the shared repository.",
                ],
                "reason": "No files to validate",
            }

        file_list = "\n".join(f"- {f['path']}" for f in files[:50])

        # Build per-requirement acceptance criteria.
        # If the orchestrator provided _original_req_ids, restrict to
        # those so fix-round subtasks (task-001-*, backend-init-*…) do
        # not pollute the acceptance requirement list.
        original_req_ids = set(
            self.config.get("_original_req_ids") or []
        )
        req_sections: list[str] = []
        req_ids: list[str] = []
        for tid, task_item in self.task_board.global_tasks.items():
            if tid.startswith("_") or tid == "scaffold":
                continue
            if original_req_ids and tid not in original_req_ids:
                continue
            req_ids.append(tid)
            req_sections.append(
                f"### Requirement [{tid}]\n{task_item.description}"
            )

        requirements_block = "\n\n".join(req_sections) if req_sections else (
            f"### Single Requirement\n{self.requirement}"
        )

        # Project metadata for context-aware validation
        artifact_type = self.config.get("artifact_type", "")
        deliverables = self.config.get("deliverables", [])
        artifact_desc = self._build_artifact_desc(artifact_type, deliverables)

        # Disable extended thinking for third-party API providers
        cli_config = dict(llm_config)
        cli_config["disable_thinking"] = True

        # ── Pre-check: verify running service is reachable ────
        service_proof: str | None = None
        if self._service_url:
            service_proof = await self._verify_service_alive()
            if not service_proof:
                logger.warning(
                    "Service URL %s is not reachable, clearing",
                    self._service_url,
                )
                # Don't tell the LLM about a dead service URL
                self._service_url = None

        # ── Phase 1: Acceptance Preparation ─────────────────────
        # Prep is ALWAYS lightweight: install validation tools only.
        # Service startup is handled by the orchestrator's
        # _start_services() before acceptance runs.
        # Prep must NEVER modify code or start services.
        svc_msg = (
            f" (service at {self._service_url})"
            if self._service_url else ""
        )
        logger.info("Running lightweight prep%s", svc_msg)
        prep_result = await self._run_prep_phase(
            cli_config, file_list, artifact_desc,
            max_turns=20,
        )
        if self._service_url:
            prep_summary = (
                f"PREP_COMPLETE (service at {self._service_url})\n"
                f"- Service verified: {(service_proof or '')[:200]}\n"
                f"- {prep_result.get('summary', '')}\n"
            )
        elif not prep_result["success"]:
            # v123: align with v110 design — don't env_failed early-exit
            # on prep failure. The env-fix skip-retry path in
            # container_orchestrator.py:17019-17024 hardcodes score=0.1
            # and bypasses code/api/ux/cross validation, producing zero
            # per_req data and meaningless feedback (2 items). Prior
            # design assumed PreCheck blocked env problems upstream, but
            # v110 removed PreCheck early-exit; prep failure is now the
            # primary env-exit path and must degrade, not short-circuit.
            # Let validation proceed best-effort: code-validation is
            # static-analysis only (doesn't need running service);
            # LLM scoring sees prep_error as hint and scores low honestly.
            prep_err = (prep_result.get("error") or "")[:500]
            logger.warning(
                "Acceptance prep failed (rc=1); continuing validation "
                "in best-effort mode. prep_error=%s", prep_err,
            )
            prep_summary = (
                "PREP_FAILED (best-effort continue)\n"
                f"- prep error: {prep_err}\n"
                "- Agents should fix build/startup issues as part of "
                "the fix round. LLM scoring will treat this as a hint."
            )
        else:
            prep_summary = prep_result["summary"]

        # ── Deterministic Playwright screenshots ──────────────
        # Skipped: ux-validation now has its own Playwright MCP
        # and captures evidence directly.  The old deterministic
        # script only captured primary_url (often the backend API)
        # which produced useless screenshots.

        # ── Make workspace read-only (OS-level enforcement) ───
        # disallowed_tools is unreliable — LLM can bypass via Bash.
        # chmod is the only hard guarantee that code won't be modified.
        # v117-A1: run synchronous os.walk + os.chmod in a thread so the
        # asyncio event loop stays schedulable (fixes v115 R3 silent hang
        # when _make_workspace_readonly's walk blocks for minutes).
        await asyncio.to_thread(self._make_workspace_readonly)

        # ── Phase 2: Acceptance Validation ──────────────────────
        # v117-A3 (downgraded to observation-only, no cancel):
        # Root cause of v115 R3 hang was event loop blocking (v117-A1 fix).
        # With event loop unblocked, ClaudeRunner's idle_timeout=300s +
        # wall_stall=1800s machinery handles stuck subprocesses naturally.
        # A3 now only *observes* — logs a warning if validation exceeds 20min
        # so we know when the idle mechanisms aren't catching something.
        async def _v117_a3_observation_timer() -> None:
            try:
                await asyncio.sleep(1200)
                logger.warning(
                    "[v117-A3-observe] Validation phase running > 20min; "
                    "idle_timeout=%ds / wall_stall=%ds should be handling this. "
                    "If this fires repeatedly, investigate for v118.",
                    300, 1800,
                )
                # Keep observing every 10min for cumulative visibility
                while True:
                    await asyncio.sleep(600)
                    logger.warning(
                        "[v117-A3-observe] Validation phase still running "
                        "(idle/wall_stall not firing)."
                    )
            except asyncio.CancelledError:
                pass

        _v117_a3_observer = asyncio.create_task(_v117_a3_observation_timer())
        try:
            full_text = await self._run_validation_phase(
                cli_config, file_list, artifact_desc,
                requirements_block, prep_summary,
            )
        except Exception as exc:
            logger.exception("Acceptance validation failed")
            self.sse.on_agent_status(
                self._ACCEPT_NODE, self._ACCEPT_AGENT, "failed",
                message=f"验收异常: {str(exc)[:200]}",
                phase="acceptance_error",
                inner_round=self.current_inner_round,
            )
            return {
                "status": "error",
                "score": 0,
                "recommendations": [str(exc)],
            }
        finally:
            _v117_a3_observer.cancel()
            # Drain the cancellation to avoid "Task was destroyed but it is pending!"
            try:
                await _v117_a3_observer
            except (asyncio.CancelledError, Exception):  # pylint: disable=broad-except
                pass
            # ALWAYS restore write permissions — even on error/timeout.
            # Subsequent fix rounds need to modify code.
            self._restore_workspace_writable()

        # Dump MCP hook log if any (helps diagnose Playwright issues)
        _hook_log = "/tmp/mcp-hook.log"
        if os.path.isfile(_hook_log):
            try:
                with open(_hook_log) as f:
                    for line in f.read().strip().splitlines()[-20:]:
                        logger.info(line)
                os.unlink(_hook_log)
            except Exception:
                pass

        if not full_text.strip():
            logger.warning("Acceptance: validation returned empty text")

        # ── Scoring ─────────────────────────────────────────────
        acceptance = await self._score_via_tool_call(
            full_text, requirements_block, req_ids, llm_config,
        )

        # 问题2: pin the requirement-id universe to round 1's canonical
        # set.  The per-req list drifts round to round (task_board churn,
        # fix-round subtasks) — R2 saw ~20 ids R1 never had, diluting
        # req_avg.  Establish the canonical set on the first round; drop
        # any per-req result whose id is not in it on later rounds.
        self._apply_canonical_req_ids(acceptance, req_ids)

        if acceptance.get("status") == "error":
            logger.warning(
                "Acceptance scoring failed. full_text (%d chars): %s",
                len(full_text),
                full_text[:1000],
            )

        # v116-2c: contract drift fatal check (before cap pipeline)
        try:
            import os as _os
            _shared = getattr(self, "_shared_dir", None) or "/workspace/shared"
            _spec_path = _os.path.join(
                _shared, "contracts", "api_spec.yaml",
            )
            if not _os.path.exists(_spec_path):
                _spec_path = _spec_path.replace(".yaml", ".json")
            # Frontend dir: try /workspace/frontend, fallback to delivery
            _frontend_candidates = [
                "/workspace/frontend",
                "/workspace/delivery/frontend",
                _os.path.join(_os.path.dirname(_shared), "frontend"),
            ]
            _frontend_dir = next(
                (p for p in _frontend_candidates if _os.path.isdir(p)),
                None,
            )
            if _os.path.exists(_spec_path) and _frontend_dir:
                _drift = _validate_contract_drift(_spec_path, _frontend_dir)
                if _drift:
                    logger.warning(
                        "[v116-2c] contract drift: %d paths (sample: %s) "
                        "→ fatal_files: shared/contracts/api_spec.json",
                        len(_drift),
                        sorted(_drift)[:5],
                    )
                    _ff = acceptance.setdefault("fatal_files", [])
                    if "shared/contracts/api_spec.json" not in _ff:
                        _ff.append("shared/contracts/api_spec.json")
                    acceptance["contract_drift_paths"] = sorted(_drift)
                else:
                    logger.debug("[v116-2c] no contract drift detected")
        except Exception as _cde:
            logger.debug("[v116-2c] drift check failed: %s", _cde)

        # peer-comm push: claimed→fail acceptance gate (v119)
        if os.environ.get("HIVECORE_PEER_PUSH", "1") != "0":
            try:
                import os as _os
                import json as _json
                _shared = getattr(self, "_shared_dir", None) or "/workspace/shared"
                _spec_path = _os.path.join(_shared, "contracts", "api_spec.json")
                if _os.path.exists(_spec_path):
                    try:
                        with open(_spec_path) as _f:
                            _spec = _json.load(_f)
                    except (_json.JSONDecodeError, OSError):
                        _spec = {}
                    _paths = _spec.get("paths") if isinstance(
                        _spec.get("paths"), dict
                    ) else {}
                    _claimed = []
                    _fake_published = []
                    for p, meta in (_paths or {}).items():
                        if not isinstance(meta, dict):
                            continue
                        _status = meta.get("status")
                        if _status == "claimed":
                            _claimed.append(p)
                            continue
                        if _status == "published":
                            # published without response_examples means
                            # backend hand-edited the status instead of
                            # running /verify (which always writes real
                            # response bodies). Treat as fake — it gives
                            # consumers no schema to code against.
                            _resp = meta.get("response_examples")
                            if not _resp or (
                                isinstance(_resp, dict) and len(_resp) == 0
                            ):
                                _fake_published.append(p)
                    _ff = acceptance.setdefault("fatal_files", [])
                    # v126.6: if UX实测过线, treat api_spec.json
                    # status=claimed/fake-published as frontend-only
                    # implementation signal, not a fatal backend failure.
                    _ux_score = (acceptance.get("phase_scores") or {}).get("ux")
                    _ux_passed = (
                        isinstance(_ux_score, (int, float))
                        and _ux_score >= 0.70
                    )
                    if _claimed:
                        if _ux_passed:
                            logger.info(
                                "[peer-comm] %d endpoint(s) status=claimed but "
                                "UX实测=%.2f≥0.70 — treating as frontend-only "
                                "implementation (e.g. localStorage), not a "
                                "fail signal: %s",
                                len(_claimed), _ux_score, _claimed[:5],
                            )
                            # Record observability but don't mark fatal
                            acceptance["unpublished_endpoints_ignored"] = _claimed
                        else:
                            logger.warning(
                                "[peer-comm] %d endpoint(s) still status=claimed "
                                "(backend /verify never transitioned or failed) "
                                "→ fail backend round: %s",
                                len(_claimed), _claimed[:5],
                            )
                            if "shared/contracts/api_spec.json" not in _ff:
                                _ff.append("shared/contracts/api_spec.json")
                            acceptance["unpublished_endpoints"] = _claimed
                    if _fake_published:
                        if _ux_passed:
                            logger.info(
                                "[peer-comm] %d endpoint(s) status=published "
                                "without response_examples but UX实测=%.2f≥0.70 "
                                "— ignoring: %s",
                                len(_fake_published), _ux_score, _fake_published[:5],
                            )
                            acceptance["fake_published_endpoints_ignored"] = _fake_published
                        else:
                            logger.warning(
                                "[peer-comm] %d endpoint(s) status=published "
                                "without response_examples (hand-edited, "
                                "skipped /verify) → fail backend round: %s",
                                len(_fake_published), _fake_published[:5],
                            )
                            if "shared/contracts/api_spec.json" not in _ff:
                                _ff.append("shared/contracts/api_spec.json")
                            acceptance["fake_published_endpoints"] = _fake_published
            except Exception as _cae:
                logger.debug(
                    "[peer-comm] claimed gate check failed: %s", _cae,
                )

        # Post-process per_requirement results
        self._post_process_per_requirement(acceptance)

        # v112: Mock 实现分数×0.5（鼓励 agents 改真 API）。只对
        # passed=True 的 Mock 扣分 —— failed 的 Mock 本就是 0 分，
        # 不需要重算。LLM 在 submit_requirements 里通过
        # is_mock_fallback 字段标记；mock_penalty_applied 作为审计
        # 标志便于事后追溯。
        _per_req_for_mock = acceptance.get("per_requirement", {}) or {}
        for _rid, _rdata in _per_req_for_mock.items():
            if not isinstance(_rdata, dict):
                continue
            if _rdata.get("is_mock_fallback") and _rdata.get("passed"):
                _original = _rdata.get("score")
                if isinstance(_original, (int, float)):
                    _rdata["score"] = _original * 0.5
                    _rdata["mock_penalty_applied"] = True

        # v112: blocked reqs 拿 0.5（不是 0），避免放大
        # 注意：Mock 与 blocked 互斥（Mock 要 passed=True；blocked 要 passed=False）
        # 同 req 不会被双重处理
        _per_req_for_block = acceptance.get("per_requirement", {}) or {}
        for _rid, _rdata in _per_req_for_block.items():
            if not isinstance(_rdata, dict):
                continue
            _blocker = _rdata.get("blocked_by_other_req", "") or ""
            if not (_blocker and not _rdata.get("passed")):
                continue
            _blocker_data = _per_req_for_block.get(_blocker)
            if not isinstance(_blocker_data, dict):
                continue  # ghost blocker id
            # v112 防递归：blocker 自己不能再被另一 req 阻塞，否则 LLM
            # 可能把 26 reqs 全标 blocked_by=A 触发"幽灵提升"
            if _blocker_data.get("blocked_by_other_req"):
                continue
            _orig = _rdata.get("score")
            if isinstance(_orig, (int, float)):
                _rdata["score"] = max(_orig, 0.5)
                _rdata["blocked_adjustment"] = True

        # v113-B: UX diagnostic cap (replaces old ux_network_no_capture flat cap)
        _ux_history = getattr(self, "_ux_tool_history", None) or []
        _api_stats = getattr(self, "_last_api_validation_stats", None) or {}
        _phase_scores = acceptance.get("phase_scores", {}) or {}
        _ux_phase_score = _phase_scores.get("ux", 1.0)
        # v114-3b: extend trigger to include ux_network signal (replaces legacy
        # ux_network_no_capture / ux_network_all_mock flat caps in _apply_score_caps)
        _ux_network = acceptance.get("ux_network", {}) or {}
        _ux_net_bad = (
            (not _ux_network.get("captured_at_all", True))
            or (
                _ux_network.get("total", 0) > 0
                and _ux_network.get("hit", 0) == 0
            )
        )
        # v126.6: skip cap when UX实测过线 — user-visible signal trumps
        # api_spec.json status field. Only cap when UX really failed
        # or networking was clearly broken.
        _ux_passed_hard = (
            isinstance(_ux_phase_score, (int, float))
            and _ux_phase_score >= 0.70
            and not _ux_net_bad
        )

        # A2: streak update is deferred until after the ux_verdict
        # exemption pass below — a round whose UX failure was caused by
        # the acceptance run's own unrestored write tests must not
        # count toward the frontend_fatal upgrade streak.
        _streak_pending: tuple[str, float] | None = None
        if not _ux_passed_hard and (
            _ux_phase_score < 0.7
            or acceptance.get("ux_failure_reason")
            or _ux_net_bad
        ):
            _reason, _verified = _classify_ux_failure(
                acceptance, _ux_history, _api_stats,
            )
            acceptance["ux_failure_reason"] = _reason
            acceptance["ux_failure_reason_verified"] = _verified
            _raw_overall = acceptance.get("score", 1.0)
            if isinstance(_raw_overall, (int, float)):
                _new_score, _cap_log = _apply_diagnostic_cap(
                    acceptance, _raw_overall, _reason,
                )
                if _new_score < _raw_overall:
                    logger.warning(
                        "[v113-B] %s raw=%.2f → final=%.2f",
                        _cap_log, _raw_overall, _new_score,
                    )
                    acceptance["score"] = _new_score
                if _reason == "verifier_incomplete":
                    acceptance["ux_rerun_suggested"] = True

            # v113-D: streak tracking — 2 rounds same reason without raw
            # improvement triggers upgrade to frontend_fatal (delegated to
            # helper for locality with the init-state declaration).
            _raw_this = (
                _raw_overall if isinstance(_raw_overall, (int, float)) else 0.0
            )
            _streak_pending = (_reason, _raw_this)

        # Record completion ratio so the score gate can see it.
        try:
            tb = self.task_board
            non_scaffold = [
                t for t in tb.global_tasks.values()
                if not (t.metadata or {}).get("is_scaffold")
            ]
            total = len(non_scaffold)
            done = sum(
                1 for t in non_scaffold
                if t.status.value == "completed"
            )
            if total > 0:
                acceptance["completion_ratio"] = done / total
                acceptance["completion_counts"] = {
                    "done": done, "total": total,
                }
        except Exception:
            pass

        # ── Three-state measurement flag ──
        # When the UX runner crashed and retries were exhausted, the UX
        # report is truncated, not evidence of a bad delivery.  Mark the
        # measurement invalid so _recalculate_score skips the ux=40
        # downgrade and the orchestrator can re-measure instead of
        # reverting on a phantom regression.
        _meas_valid = getattr(self, "_ux_measurement_valid", True)
        acceptance["measurement_valid"] = _meas_valid
        if not _meas_valid:
            acceptance["measurement_invalid_reason"] = getattr(
                self, "_ux_measurement_invalid_reason", "",
            )

        # P0: distil the free-form ux-validation report into a structured,
        # evidence-anchored blocker verdict via a forced tool_use call.
        # _recalculate_score reads acceptance["ux_verdict"] to decide the
        # ux clamp — the old substring scanner false-positived on negated
        # statements ("无 console error").  A verdict of None (extraction
        # unavailable after retry) records ux_verdict_unavailable and does
        # not clamp.
        # 来源: orchestration/_acceptance.py _extract_ux_verdict
        # A2: acceptance-writes ledger recorded by the api-validation
        # phase (missing/corrupt file ⇒ [] ⇒ no exemption).
        _acc_writes = self._load_acceptance_writes()
        _acc_unrestored = _unrestored_writes(_acc_writes)
        _round_acceptance_induced = False
        _ux_report_for_verdict = getattr(self, "_ux_report_raw", "") or ""
        if _ux_report_for_verdict.strip():
            _ux_verdict = await self._extract_ux_verdict(
                _ux_report_for_verdict, llm_config,
            )
            if _ux_verdict is None:
                acceptance["ux_verdict_unavailable"] = True
            else:
                # A2: issues that trace back to the acceptance run's own
                # unrestored write tests are self-inflicted damage, not
                # delivery defects — exempt them from the blocking
                # verdict before _recalculate_score consumes it.  Runs
                # unconditionally: the __acctest__ marker fallback works
                # even when the ledger is missing (api-validation killed
                # before cleanup/ledger write).
                _genuine, _induced = _filter_acceptance_induced_issues(
                    _ux_verdict.get("issues") or [], _acc_writes,
                )
                if _induced:
                    logger.warning(
                        "[acceptance-induced] %d UX issue(s) matched "
                        "unrestored acceptance write(s) — exempted "
                        "from blocking: %s",
                        len(_induced),
                        [
                            f"{i.get('page', '')}: "
                            f"{i.get('symptom', '')}"
                            for i in _induced if isinstance(i, dict)
                        ],
                    )
                    _ux_verdict["issues"] = _genuine
                    acceptance["acceptance_induced_issues"] = _induced
                    _genuine_product = [
                        i for i in _genuine
                        if isinstance(i, dict)
                        and str(i.get("kind", "")).lower() == "product"
                    ]
                    if (
                        _ux_verdict.get("blocking")
                        and not _genuine_product
                    ):
                        logger.warning(
                            "[acceptance-induced] every blocking issue "
                            "is acceptance-induced — verdict downgraded "
                            "to non-blocking",
                        )
                        _ux_verdict["blocking"] = False
                    _round_acceptance_induced = not _genuine_product
                acceptance["ux_verdict"] = _ux_verdict
                # P0/问题1a: the forced-tool_use verdict carries a numeric
                # 0-100 ux score.  When the primary scoring call omitted
                # user_experience.score (its absence collapses the overall
                # into the min(req_avg, 0.70) branch of _recalculate_score),
                # seed it here so the deterministic recalc has a real ux
                # signal instead of defaulting to 0.
                _verdict_score = _ux_verdict.get("score")
                if (
                    _verdict_score is not None
                    and acceptance.get("ux_score") is None
                ):
                    _ux_obj = acceptance.get("user_experience")
                    if not isinstance(_ux_obj, dict):
                        _ux_obj = {}
                        acceptance["user_experience"] = _ux_obj
                    if _ux_obj.get("score") is None:
                        _ux_obj["score"] = _verdict_score
                        acceptance["ux_score_source"] = "ux_verdict_tool"

        # A2: apply the deferred streak update — acceptance-induced
        # rounds do not count toward the frontend_fatal upgrade streak.
        if _streak_pending is not None:
            if _round_acceptance_induced:
                logger.warning(
                    "[acceptance-induced] UX failure this round is "
                    "attributed to unrestored acceptance writes — "
                    "not counted toward the failure streak",
                )
            else:
                self._update_ux_failure_streak(
                    acceptance, _streak_pending[0], _streak_pending[1],
                )

        # ── Deterministic score: override LLM's subjective number ──
        self._recalculate_score(
            acceptance,
            ux_report=getattr(self, "_ux_report_raw", ""),
            api_report=getattr(self, "_api_report_raw", ""),
        )

        # ── Build owner-partitioned action items for the fix round ──
        # v108 T7: pass file-prefix ownership map + active agents so
        # per-requirement failures route through _route_action_item
        # and multi-owner items land in the collaborative bucket.
        _consensus_source = getattr(self, "_consensus", {}) or {}
        _prefix_map = _build_file_prefix_ownership_map(
            _consensus_source.get("repos", []),
        )
        _active_agents = [
            {
                "agent_id": aid,
                "role": getattr(inst, "role", "") or "",
            }
            for aid, inst in (self._agent_instances or {}).items()
        ]
        self._build_action_items(
            acceptance,
            ux_report=getattr(self, "_ux_report_raw", ""),
            api_report=getattr(self, "_api_report_raw", ""),
            ownership_map=_prefix_map,
            active_agents=_active_agents,
        )

        # A2: unrestored acceptance writes → explicit restoration
        # directive for the fix round, so runtime data damaged by the
        # write tests gets repaired instead of resurfacing as a phantom
        # defect next round.
        if _acc_unrestored:
            _restore_bucket = acceptance.setdefault(
                "action_items", {},
            ).setdefault("backend", [])
            for _w in _acc_unrestored[:10]:
                _restore_bucket.append({
                    "owner": "backend",
                    "type": "restore_record",
                    "detail": (
                        "验收测试对既有记录执行了 "
                        f"{str(_w.get('method') or '?').upper()} "
                        f"{_w.get('url') or '?'} 且未恢复 — "
                        "请将该记录恢复至初始状态"
                        "（名称/字段/关联资源全部复原）"
                    ),
                    "req": "",
                })

        # Acceptance temp-record residue (validator terminated before
        # cleanup — ledger may be missing entirely): any UX evidence
        # mentioning the __acctest__ marker means test records leaked
        # into runtime data.  Tell the fix round to purge them and
        # re-check seed data instead of treating them as content.
        _induced_all = acceptance.get("acceptance_induced_issues") or []
        _has_acctest_residue = any(
            ACCTEST_MARKER in " ".join(
                str(i.get(k) or "")
                for k in ("evidence", "symptom")
            ).lower()
            for i in _induced_all if isinstance(i, dict)
        )
        if _has_acctest_residue:
            acceptance.setdefault(
                "action_items", {},
            ).setdefault("backend", []).append({
                "owner": "backend",
                "type": "restore_record",
                "detail": (
                    "运行数据中存在带 __acctest__ 标记的验收测试残留"
                    "记录 — 请删除所有此类记录,并复核种子数据完整性"
                    "（缺失则重新写入）"
                ),
                "req": "",
            })

        # ── Acceptance Roundtable: git blame + ask_peer ──────────
        # When agents are still alive, ask responsible agents about
        # failures via A2A before returning the final result.
        # measurement_invalid leaves score=None (unmeasured, not a
        # failure) — coerce to 0.0 only for this numeric gate so
        # ``None < 0.9`` never raises.
        _score_gate = acceptance.get("score")
        if not isinstance(_score_gate, (int, float)):
            _score_gate = 0.0
        if (
            self._agent_instances
            and self._executor
            and _score_gate < 0.9
        ):
            roundtable_issues = await self._acceptance_roundtable(
                acceptance, full_text,
            )
            if roundtable_issues:
                acceptance["roundtable_issues"] = roundtable_issues

        # Emit final acceptance status via SSE
        score = acceptance.get("score", 0)
        status = acceptance.get("status", "error")
        # Three-state: measurement_invalid carries score=None (the round
        # was never actually measured).  Render "N/A" instead of doing
        # arithmetic on None.
        _pct = self._fmt_score_pct(score)
        if status in ("passed", "partial"):
            self.sse.on_agent_status(
                self._ACCEPT_NODE, self._ACCEPT_AGENT, "completed",
                message=f"验收完成: {status} ({_pct})",
                phase="acceptance_done",
                inner_round=self.current_inner_round,
            )
        else:
            self.sse.on_agent_status(
                self._ACCEPT_NODE, self._ACCEPT_AGENT, "failed",
                message=f"验收失败: {status} ({_pct})",
                phase="acceptance_error",
                inner_round=self.current_inner_round,
            )

        logger.info(
            "Acceptance result: round=%s score=%s status=%s per_req=%d",
            self.config.get("_current_round", 1),
            acceptance.get("score"),
            acceptance.get("status"),
            len(acceptance.get("per_requirement", {})),
        )

        # Score floor gate: compare to the previous round's score to
        # detect regression (fix round broke something that was
        # passing before).  We don't roll back automatically yet —
        # that needs more plumbing — but we flag it loudly so humans
        # and the next fix round see it.
        self._check_regression(acceptance)

        # Generate and upload Markdown acceptance report
        report_s3_key = self._upload_report(
            full_text, acceptance, requirements_block,
        )
        if report_s3_key:
            acceptance["report_s3_key"] = report_s3_key

        # ── Surface the structured acceptance result over SSE ─────────
        # ``on_agent_status`` above only emits ``agent_completed`` with
        # the message text — the AcceptanceDrawer needs the structured
        # score / per-requirement breakdown / status / report key to
        # render Act 4 (scoreboard) and Act 5 (final report card).
        # We publish a dedicated ``acceptance_completed`` event with
        # ``node_id="accept-main"`` so ``AcceptanceEventsView`` (which
        # filters Redis history by that node id) also includes it in
        # the backfill response, keeping reconnects in sync.
        try:
            per_req_raw = acceptance.get("per_requirement", {}) or {}
            per_req_list = []
            for req_id, info in per_req_raw.items():
                if isinstance(info, dict):
                    per_req_list.append({
                        "req_id": str(req_id),
                        "passed": bool(info.get("passed", False)),
                        "score": float(info.get("score", 0)),
                        "reason": str(info.get("reason", "")),
                    })
            self.sse._publish(
                "acceptance_completed",
                {
                    "node_id": self._ACCEPT_NODE,
                    "phase": (
                        "acceptance_done"
                        if status in ("passed", "partial")
                        else "acceptance_error"
                    ),
                    "inner_round_number": self.current_inner_round,
                    "score": (
                        float(score)
                        if isinstance(score, (int, float))
                        else None
                    ),
                    "status": status,
                    "per_requirement": per_req_list,
                    "report_s3_key": report_s3_key or "",
                },
            )
        except Exception as exc:
            logger.warning(
                "Failed to publish acceptance_completed event: %s", exc,
            )

        # Aggregate usage from prep + all validation sub-phases
        total_usage: dict[str, int | float] = {}
        _usage_sources = [
            prep_result.get("usage", {}),
            getattr(self, "_code_validation_usage", {}),
            getattr(self, "_api_validation_usage", {}),
            getattr(self, "_ux_validation_usage", {}),
            # Legacy: single-phase validation usage (if still set)
            getattr(self, "_validation_usage", {}),
        ]
        for u in _usage_sources:
            for k, v in (u or {}).items():
                if isinstance(v, (int, float)):
                    total_usage[k] = total_usage.get(k, 0) + v
        if total_usage:
            acceptance["usage"] = total_usage

        # Surface the raw cross-diagnosis text so the defect-driven fix
        # round (container_orchestrator._build_fix_graph_data) can
        # cluster failed requirements around their root cause.
        acceptance["cross_diagnosis"] = getattr(
            self, "_diagnosis_report_raw", "",
        )

        # Round finished — current results become "previous round" for
        # regression marking (cross-round copy lives in
        # config["_prev_acceptance_per_req"], written by orchestrator).
        _final_per_req = acceptance.get("per_requirement", {})
        if isinstance(_final_per_req, dict) and _final_per_req:
            self._prev_per_requirement = _final_per_req

        return acceptance

    # ------------------------------------------------------------------
    # Acceptance Roundtable: git blame + ask_peer
    # ------------------------------------------------------------------

    async def _acceptance_roundtable(
        self,
        acceptance: dict[str, Any],
        validation_text: str,
    ) -> list[dict[str, Any]]:
        """Ask responsible agents about issues found during validation.

        For each failed requirement, uses ``git blame`` to identify the
        agent that authored the relevant code, then sends an A2A peer
        query asking the agent to explain and fix the issue.

        Args:
            acceptance: Acceptance result dict with ``per_requirement``.
            validation_text: Raw validation output text.

        Returns:
            List of issue dicts with agent responses.
        """
        per_req = acceptance.get("per_requirement", {})
        issues: list[dict[str, Any]] = []
        # B1+B2: group issues by responsible agent; fullstack /
        # cross-service issues with no single owner are deferred to
        # next round's consensus via pending_for_next_round.
        per_agent: dict[str, list[dict[str, Any]]] = {}
        deferred: list[dict[str, Any]] = []

        # v104 #1-A / v108 T7: build both file-prefix ownership map
        # (for the new list-returning resolver) and the legacy
        # repo-name map (kept for the secondary file_hint fallback at
        # the bottom of this loop).  Falls back empty if no repos.
        _consensus_source = getattr(self, "_consensus", {}) or {}
        _file_owner_map = _build_file_ownership_map(
            _consensus_source.get("repos", []),
        )
        _prefix_map = _build_file_prefix_ownership_map(
            _consensus_source.get("repos", []),
        )
        _active_agents = [
            {
                "agent_id": aid,
                "role": getattr(inst, "role", "") or "",
            }
            for aid, inst in (self._agent_instances or {}).items()
        ]

        for rid, rdata in per_req.items():
            if not isinstance(rdata, dict):
                continue
            if rdata.get("passed"):
                continue

            reason = rdata.get("reason", "未通过验收")
            file_hint = rdata.get("file", "")
            line_hint = rdata.get("line", 0)

            issue: dict[str, Any] = {
                "requirement_id": rid,
                "reason": reason,
                "file": file_hint,
                "agent_id": None,
                "agent_response": None,
            }

            # v108 T7: route via _resolve_owners (list[str]).  When
            # multiple agents own the affected files, mark the issue
            # collaborative and defer to next round's Manager consensus
            # for leader/follower decomposition.
            _resolved = _resolve_owners(
                rdata, _prefix_map, _active_agents,
            )
            if len(_resolved) > 1:
                issue["collaborative"] = True
                issue["involved_agents"] = _resolved
                # Skip per-agent roundtable; defer to Manager R2.
                deferred.append(issue)
                continue
            agent_id = _resolved[0] if _resolved else None
            # Guard against round-robin returning "unassigned" — treat
            # as no match so the git-blame fallback below can still
            # run.
            if agent_id == "unassigned":
                agent_id = None

            # Attempt git blame to find the responsible agent (fallback 2)
            if not agent_id and file_hint and os.path.isfile(
                os.path.join(self.workspace.repo_dir, file_hint)
            ):
                blame_line = max(1, int(line_hint or 1))
                try:
                    blame_out = subprocess.run(
                        [
                            "git", "blame", "-e",
                            "-L", f"{blame_line},{blame_line + 5}",
                            "--", file_hint,
                        ],
                        cwd=self.workspace.repo_dir,
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    if blame_out.returncode == 0:
                        agent_id = self._extract_agent_from_blame(
                            blame_out.stdout,
                        )
                except Exception:
                    logger.debug(
                        "git blame failed for %s:%s", file_hint, blame_line,
                        exc_info=True,
                    )

            # Fallback: look up the agent assigned to this requirement
            if not agent_id:
                agent_id = self._find_agent_for_requirement(rid)

            # v104 #1-A: file-ownership-map fallback (repo-prefix match)
            if not agent_id and file_hint:
                agent_id = _resolve_owner_for_file(
                    file_hint, _file_owner_map,
                )

            issue["agent_id"] = agent_id

            # B2: route by owner class —
            # - Known agent in our instance pool → Roundtable
            # - Unknown / no owner → defer to next round's consensus
            if agent_id and agent_id in self._agent_instances:
                per_agent.setdefault(agent_id, []).append(issue)
            else:
                deferred.append(issue)

        # Cap each agent at K issues, severity-ordered (highest
        # severity first; severity is missing here, so keep input
        # order but cap count).
        K_PER_AGENT = 5
        for aid, lst in per_agent.items():
            if len(lst) > K_PER_AGENT:
                deferred.extend(lst[K_PER_AGENT:])
                per_agent[aid] = lst[:K_PER_AGENT]

        # A4: global short-circuit state shared across concurrent
        # groups (single event loop — mutations only happen between
        # awaits, so no locking needed).  Once every participating
        # agent has completed >= 1 attempt with zero real responses,
        # the drift is systemic and remaining interviews are skipped
        # (downstream summarisation already handles placeholder
        # answers).  Decision logic lives in the module-level pure
        # function _should_short_circuit_roundtable.
        _rt_participating = set(per_agent.keys())
        _rt_attempted: set[str] = set()
        _rt_state = {"real": 0, "tripped": False}

        # B4: run agent groups concurrently; within one agent keep
        # serial (prevents queueing conflicts on the agent's board).
        async def _process_group(
            agent_id: str, ai_list: list[dict[str, Any]],
        ) -> list[dict[str, Any]]:
            inst = self._agent_instances[agent_id]
            processed: list[dict[str, Any]] = []
            # qwen drift (see roundtable_0_chars RCA): under long
            # failed-req context the model probabilistically emits no
            # final text, and because the drift is state-correlated the
            # in-call retry rarely helps either.  Each empty interview
            # costs two full A2A round-trips (~8-9 min observed, round
            # 270b004d) for a zero-information placeholder, so after 2
            # consecutive empties stop interviewing this agent — the
            # reverify phase validates evidence from code and does not
            # depend on these answers.
            consecutive_empty = 0
            for ai in ai_list:
                rid = ai["requirement_id"]
                if _rt_state["tripped"] or _should_short_circuit_roundtable(
                    _rt_participating, _rt_attempted, _rt_state["real"],
                ):
                    if not _rt_state["tripped"]:
                        _rt_state["tripped"] = True
                        logger.warning(
                            "Roundtable: all %d agent(s) attempted with "
                            "0 real responses (placeholders only, qwen "
                            "drift) — short-circuiting all remaining "
                            "interviews",
                            len(_rt_participating),
                        )
                    ai["agent_response"] = (
                        "[skipped — roundtable short-circuited: every "
                        "agent returned only placeholder responses "
                        "(qwen drift); deferring to reverify]"
                    )
                    processed.append(ai)
                    continue
                if consecutive_empty >= 2:
                    ai["agent_response"] = (
                        "[skipped — agent kept emitting empty final "
                        "text (qwen drift); deferring to reverify]"
                    )
                    processed.append(ai)
                    continue
                q = f"验收发现问题（需求 [{rid}]）：{ai['reason']}\n"
                if ai.get("file"):
                    q += f"相关文件：{ai['file']}\n"
                q += "请分析问题原因并修复。修复后 git push。"
                try:
                    resp = await self._ask_agent(inst, q)
                    ai["agent_response"] = resp
                    _rt_attempted.add(agent_id)
                    # A4: placeholder recognised via the sentinel type
                    # returned by _ask_agent, not by string sniffing.
                    _is_placeholder = resp is None or isinstance(
                        resp, _PlaceholderResponse,
                    )
                    if not _is_placeholder:
                        _rt_state["real"] += 1
                    if _is_placeholder:
                        consecutive_empty += 1
                        if consecutive_empty >= 2:
                            logger.warning(
                                "Roundtable: %s emitted 2 consecutive "
                                "empty responses — skipping its "
                                "remaining %d interview(s)",
                                agent_id,
                                len(ai_list) - len(processed) - 1,
                            )
                    else:
                        consecutive_empty = 0
                    logger.info(
                        "Roundtable: agent %s responded to [%s] "
                        "(%d chars)",
                        agent_id, rid, len(resp or ""),
                    )
                except Exception:
                    _rt_attempted.add(agent_id)
                    logger.warning(
                        "Roundtable: failed to query agent %s for "
                        "[%s]", agent_id, rid, exc_info=True,
                    )
                processed.append(ai)
            return processed

        if per_agent:
            group_results = await asyncio.gather(
                *[
                    _process_group(aid, al)
                    for aid, al in per_agent.items()
                ],
                return_exceptions=True,
            )
            for gr in group_results:
                if isinstance(gr, list):
                    issues.extend(gr)

        # B2: expose deferred issues to next round's fix consensus.
        # v108 T7: preserve collaborative flag + involved_agents so
        # next round's Manager R2 knows it must decompose.
        if deferred:
            def _serialize(d: dict[str, Any]) -> dict[str, Any]:
                payload: dict[str, Any] = {
                    "rid": d["requirement_id"],
                    "reason": (d.get("reason") or "")[:300],
                    "file": d.get("file") or "",
                }
                if d.get("collaborative"):
                    payload["collaborative"] = True
                    payload["involved_agents"] = d.get(
                        "involved_agents"
                    ) or []
                return payload

            acceptance["pending_for_next_round"] = [
                _serialize(d) for d in deferred
            ]
            collab_count = sum(
                1 for d in deferred if d.get("collaborative")
            )
            logger.info(
                "Roundtable: %d issue(s) deferred to next round "
                "(collaborative=%d, fullstack/no-owner/over-cap=%d)",
                len(deferred), collab_count,
                len(deferred) - collab_count,
            )

        # case 3 死锁修复: 不再用 agent_response 当 trigger 信号.
        # agent 在 tool_use only 模式下可能没产 final text 但已 git push,
        # 让 reverify 用代码事实判断,而非预筛.  实证: 1ed6bfa7 R4 全部
        # agent (0 chars) 实际多数都已经 commit 了改动.
        await self._dispatch_reverify_after_roundtable(acceptance, issues)

        return issues

    async def _dispatch_reverify_after_roundtable(
        self,
        acceptance: dict[str, Any],
        issues: list[dict[str, Any]],
    ) -> None:
        """Re-verify ALL dispatched rids (case 3 死锁修复).

        Background: prior to this fix, ``touched`` was filtered by
        ``i.get("agent_response")``.  qwen3.5-plus 偶发跳过 final
        text turn 即 case 3 (executor.py:_handle_peer_query — agent
        did real work via Read/Write/Bash + git push but emitted no
        final summary text), making agent_response empty and falsely
        bypassing reverify.  1ed6bfa7 R4 实证: 11/11 task rc=0 +
        output_tokens 1k-25k 但 result.text="".

        Fix: trigger reverify for every dispatched rid (rid that
        has a known agent in our instance pool).  Reverify itself
        inspects on-disk code via verifier LLM and is silent on
        failure — no false positives, only catches missed positives.
        """
        if not issues:
            return
        dispatched = [
            i for i in issues
            if i.get("requirement_id")
            and i.get("agent_id") in self._agent_instances
        ]
        if not dispatched:
            return

        rids = [i["requirement_id"] for i in dispatched]
        acceptance["roundtable_dispatched"] = rids
        logger.info(
            "Roundtable: %d rid(s) dispatched for reverify",
            len(rids),
        )
        try:
            await self._reverify_after_roundtable(acceptance, dispatched)
        except Exception as exc:
            logger.warning(
                "_reverify_after_roundtable raised: %s",
                exc, exc_info=True,
            )

    async def _reverify_after_roundtable(
        self,
        acceptance: dict[str, Any],
        processed_issues: list[dict[str, Any]],
    ) -> None:
        """v135: catch the acceptance-roundtable hot-patch race.

        Acceptance gives a *raw* score from the LLM tool_use, then runs
        Roundtable which sends ask_peer to agents — agents commit fixes
        in seconds, but the score is already frozen.  This method
        bridges the gap by:

          1. ``git pull`` /workspace/delivery so we see latest commits.
          2. For each processed (agent acknowledged) issue, ask a
             focused verifier LLM (one short prompt, no tool budget)
             whether the requirement now passes on the latest code.
          3. Upgrade ``per_requirement[rid]`` for passes (passed=True,
             score=1.0, ``roundtable_fixed=True`` audit flag).
          4. Recompute ``acceptance.score`` and ``status`` via the
             composite ``_recalculate_score`` (0.5ux+0.3api+0.2req,
             all gates) — never a bare per_requirement mean — if any
             req got upgraded.

        Silent on failure — if the verifier LLM times out or
        misbehaves, we leave the original score (the existing v131/v133
        baseline behaviour).
        """
        if not processed_issues:
            return
        delivery_dir = getattr(self.workspace, "repo_dir", None) or "/workspace/delivery"
        # Step 1: pull latest. Best-effort; if this fails we still
        # try the verifier (it'll see whatever's on disk).
        try:
            import subprocess
            await asyncio.to_thread(
                subprocess.run,
                ["git", "-C", delivery_dir, "pull",
                 "--rebase", "--autostash"],
                capture_output=True, text=True, timeout=30,
            )
        except Exception as exc:
            logger.warning("[v135] git pull delivery failed: %s", exc)

        cli_config = self.config.get("cli_config", {}) or {}

        # Step 2: per-rid quick verify. Run sequentially — these are
        # cheap reads, parallel adds noise without much wallclock
        # benefit since we're <=5 reqs typically.
        try:
            from claude_runner import ClaudeRunner
        except ImportError:
            logger.warning("[v135] claude_runner unavailable — skip re-verify")
            return

        runner = ClaudeRunner(sse=self.sse)
        per_req = acceptance.setdefault("per_requirement", {})
        upgraded: list[str] = []

        for issue in processed_issues:
            rid = issue.get("requirement_id") or issue.get("rid")
            if not rid:
                continue
            cur = per_req.get(rid)
            if not isinstance(cur, dict):
                continue
            if cur.get("passed"):
                continue  # already passing; skip

            req_desc = cur.get("description") or cur.get("notes") or ""
            reason = issue.get("reason", "")
            agent_resp_excerpt = (issue.get("agent_response") or "")[:500]
            file_hint = issue.get("file") or cur.get("file") or ""

            prompt = (
                "你是验收复检员。一个 agent 刚刚在 roundtable 阶段被要求修复以下需求,"
                "他已经提交并 push 了改动。请基于 latest 代码判断该需求现在是否真的通过。\n\n"
                f"需求 ID: {rid}\n"
                f"需求描述: {req_desc}\n"
                f"原 fail 原因: {reason}\n"
                + (f"涉及文件: {file_hint}\n" if file_hint else "")
                + "\nAgent 回复(前 500 字):\n" + agent_resp_excerpt
                + "\n\n你的任务:\n"
                "1. 用 Read / Grep 实际读相关代码 (cwd 已经是最新 delivery 仓库)。\n"
                "2. 判断当前代码是否满足需求(不是是否完美,而是核心功能是否到位)。\n"
                "3. 输出**单行 JSON** 在最后一行: "
                '{\"verdict\":\"pass\"|\"fail\",\"evidence\":\"<file:line 引用>\"}\n\n'
                "约束:max_turns=8。verdict=pass 必须有具体 file:line 证据。"
            )
            try:
                result = await runner.run(
                    prompt,
                    cwd=delivery_dir,
                    model=cli_config.get("model", ""),
                    max_turns=8, idle_timeout=120,
                    api_key=cli_config.get("anthropic_api_key", ""),
                    base_url=cli_config.get("anthropic_base_url", ""),
                    phase="reverify",
                    disable_thinking=cli_config.get(
                        "disable_thinking", False,
                    ),
                )
                text = (result.text or "").strip()
            except Exception as exc:
                logger.warning(
                    "[v135] re-verify %s LLM call failed: %s", rid, exc,
                )
                continue

            # Parse last JSON line
            verdict = ""
            for line in reversed(text.splitlines()):
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    obj = json.loads(line)
                    verdict = str(obj.get("verdict", "")).lower()
                    break
                except json.JSONDecodeError:
                    continue
            if verdict == "pass":
                cur["passed"] = True
                cur["score"] = 1.0
                cur["roundtable_fixed"] = True
                upgraded.append(rid)
                logger.info(
                    "[v135] re-verify %s → PASS (upgraded)", rid,
                )
            else:
                logger.info(
                    "[v135] re-verify %s → fail/unclear (kept)", rid,
                )

        # Step 3: recompute score if anything got upgraded.
        #
        # 问题A: never overwrite the composite score with a naive
        # per_req average.  The scored acceptance dict carries the
        # 0.5*ux + 0.3*api + 0.2*req composite plus every gate (ux
        # floor, completion, api-error).  A bare mean threw all of that
        # away — round 83981bf5 shipped 54/79 = 0.6835 (16-digit match
        # to the per_req average) with ux/api weight fully evaporated.
        # Re-run _recalculate_score so the composite formula and gates
        # are reapplied over the upgraded per_req scores; it also
        # recomputes status, so the manual threshold ladder is gone.
        # 来源: orchestration/_acceptance.py:7379 _recalculate_score
        if upgraded:
            acceptance["roundtable_upgraded_reqs"] = upgraded
            old_score = acceptance.get("score", 0)
            try:
                self._recalculate_score(
                    acceptance,
                    ux_report=getattr(self, "_ux_report_raw", "") or "",
                    api_report=getattr(self, "_api_report_raw", "") or "",
                )
            except Exception as exc:
                # Defensive: a recompute failure must not corrupt the
                # prior score.  Keep the pre-upgrade score untouched.
                logger.warning(
                    "[v135] re-verify recompute failed (%s); "
                    "keeping prior score %.4f",
                    exc, old_score if isinstance(
                        old_score, (int, float),
                    ) else 0.0,
                )
            else:
                logger.info(
                    "[v135] re-verify upgraded %d req(s); "
                    "score %.4f → %.4f (composite), status=%s",
                    len(upgraded),
                    old_score if isinstance(old_score, (int, float)) else 0.0,
                    acceptance.get("score") if isinstance(
                        acceptance.get("score"), (int, float),
                    ) else 0.0,
                    acceptance.get("status"),
                )

    def _check_regression(self, acceptance: dict[str, Any]) -> None:
        """Compare this round's score to the previous round's.

        If a fix round lost more than the allowed threshold — or made
        a previously passing requirement fail — the delta is flagged
        in ``acceptance['regression']`` so humans can see it and the
        next fix round's prompt can include an explicit "do not
        break these" guard.

        v116-5a: cap_reason-aware threshold.  When the current round's
        cap reason differs from the previous round's cap reason (i.e.
        the failure scenario shifted, e.g. backend_drift → mixed), the
        regression check is relaxed to 0.05 (5pp) tolerance to avoid
        triggering a global revert on a mere context switch.  When
        reasons are the same (or absent), the strict 0.02 (2pp)
        threshold is used.
        """
        round_number = getattr(self, "_round_number", None)
        project_id = getattr(self, "_project_id", None)
        if not round_number or round_number <= 1 or not project_id:
            return
        prev_round = round_number - 1
        try:
            from execution.models import ExecutionRound
            prev = ExecutionRound.objects.filter(
                project_id=project_id,
                round_number=prev_round,
            ).order_by("-created_at").first()
        except Exception:
            return
        if not prev or not prev.acceptance_map:
            return
        prev_am = prev.acceptance_map or {}
        prev_score = prev_am.get("score")
        if not isinstance(prev_score, (int, float)):
            return
        score = acceptance.get("score", 0)
        # Three-state: measurement_invalid leaves score=None (unmeasured).
        # An unmeasured round is neither pass nor regression — skip.
        if not isinstance(score, (int, float)):
            return
        if prev_score > 1:
            prev_score = prev_score / 100.0
        if score > 1:
            score = score / 100.0
        delta = score - prev_score

        # v116-5a: compare cap reason between prev and current round to
        # decide threshold.  If the failure scenario changed (different
        # cap_reason / recalc_note), allow 5pp tolerance; same reason →
        # strict 2pp.
        cur_cap_reason = (
            acceptance.get("ux_network_cap_reason")
            or acceptance.get("recalc_note")
            or ""
        )
        prev_cap_reason = (
            prev_am.get("ux_network_cap_reason")
            or prev_am.get("recalc_note")
            or ""
        )
        if cur_cap_reason and prev_cap_reason and cur_cap_reason != prev_cap_reason:
            threshold = 0.05  # 5pp — cap path changed, relaxed tolerance
            logger.info(
                "[v116-5a] cap reason changed (%r → %r); relaxed "
                "regression threshold=%.2f",
                prev_cap_reason[:40], cur_cap_reason[:40], threshold,
            )
        else:
            threshold = 0.02  # 2pp — same scenario, strict

        regressed_reqs: list[str] = []
        prev_per_req = prev_am.get("per_requirement", {}) or {}
        cur_per_req = acceptance.get("per_requirement", {}) or {}
        for rid, prev_data in prev_per_req.items():
            if not isinstance(prev_data, dict):
                continue
            prev_passed = prev_data.get("passed") or (
                isinstance(prev_data.get("score"), (int, float))
                and prev_data["score"] >= 0.5
            )
            if not prev_passed:
                continue
            cur_data = cur_per_req.get(rid, {})
            if not isinstance(cur_data, dict):
                continue
            cur_passed = cur_data.get("passed") or (
                isinstance(cur_data.get("score"), (int, float))
                and cur_data["score"] >= 0.5
            )
            if not cur_passed:
                regressed_reqs.append(rid)
        if delta < -threshold or regressed_reqs:
            acceptance["regression"] = {
                "prev_round": prev_round,
                "prev_score": round(prev_score, 2),
                "cur_score": round(score, 2),
                "delta": round(delta, 2),
                "regressed_reqs": regressed_reqs,
                "threshold": threshold,
                "cap_reason_changed": cur_cap_reason != prev_cap_reason,
            }
            logger.warning(
                "Regression detected: R%d=%.0f%% → R%d=%.0f%% "
                "(Δ=%+.0f%%, threshold=%.2f), %d previously-passing req(s) "
                "now failing: %s",
                prev_round, prev_score * 100,
                round_number, score * 100,
                delta * 100, threshold, len(regressed_reqs),
                ", ".join(regressed_reqs[:5]),
            )

    @staticmethod
    def _extract_agent_from_blame(blame_text: str) -> str | None:
        """Extract agent_id from git blame output.

        Agent commits use ``user.email = "{agent_id}@hivecore"``.

        Args:
            blame_text: Raw ``git blame -e`` output.

        Returns:
            Agent ID string, or None if not found.
        """
        # Pattern: <agent-id@hivecore>
        match = re.search(r"<([^@]+)@hivecore>", blame_text)
        return match.group(1) if match else None

    def _find_agent_for_requirement(self, req_id: str) -> str | None:
        """Look up the agent assigned to a requirement via task_board.

        Args:
            req_id: Requirement / node ID.

        Returns:
            Agent ID, or None.
        """
        for agent_id, board in self.task_board.agent_boards.items():
            if hasattr(board, "tasks") and req_id in board.tasks:
                return agent_id
        return None

    async def _ask_agent(
        self, inst: Any, question: str,
    ) -> str | None:
        """Send a peer query to an agent via A2A and return the answer.

        Background: qwen3.5-plus 偶发不输出 final text(memory
        ``roundtable_0_chars_rca.md``) — agent 实际通过工具调用干了活,
        但 LLM 跳过最后一个文本回合,``output_text`` 是空的。

        v126.6 change: dropped retries from 2 to 1 (no retry). Reason:
        each retry takes idle_timeout=300s on sidecar; with N action
        items × 2 retries = 5min × 2N stuck time. With this fix paired
        with Task 1+2 (UX-passed rounds never enter fix loop), the only
        times we land here are when UX really failed — retrying doesn't
        fix qwen drift, just amplifies the lag.

        Args:
            inst: Agent instance with ``.url`` and ``.agent_id`` attrs.
            question: Question text to send.

        Returns:
            Agent's text response, or placeholder if empty / None on failure.
        """
        # Tail anchor against qwen tool-call drift.  Ablation (2026-07-22,
        # 6 runs/arm): baseline long-context+tools = 3/6 empty final text;
        # with this explicit "end in prose" instruction = 0/6, while
        # keeping tools (tools-off also gives 0/6 but much thinner
        # answers).  The drift is qwen stopping on its last tool call
        # without a closing message — so tell it the last step must be
        # prose.  来源: memory roundtable_0_chars_rca 复现配方.
        question = (
            f"{question}\n\n"
            "【输出要求】完成分析后,你必须以一段纯文本总结结束回复"
            "(问题原因+修复方案/已做修复),不得以工具调用作为最后一步。"
        )
        try:
            result = await self._executor.execute_node(
                node_id=f"roundtable-{inst.agent_id}",
                agent_url=inst.url,
                agent_role=getattr(inst, "role", "agent"),
                context=question,
                metadata={
                    "type": "peer_query",
                    "from_agent": "acceptance",
                    "attempt": "1",
                },
            )
            output_text = result.get("output_text", "") or ""
            if output_text:
                return output_text
            # [v165] v126.6 dropped retries entirely here, but a single
            # empty-text retry costs one idle_timeout at most and often
            # recovers the qwen-drift case (agent re-emits its final
            # turn). Retry once; only fall back to the placeholder if the
            # retry is also empty.
            logger.warning(
                "[v165] ask_agent %s empty final text — retrying once",
                inst.agent_id,
            )
            retry = await self._executor.execute_node(
                node_id=f"roundtable-{inst.agent_id}",
                agent_url=inst.url,
                agent_role=getattr(inst, "role", "agent"),
                context=question,
                metadata={
                    "type": "peer_query",
                    "from_agent": "acceptance",
                    "attempt": "2",
                },
            )
            retry_text = retry.get("output_text", "") or ""
            if retry_text:
                return retry_text
            logger.warning(
                "ask_agent: %s empty final text after retry — "
                "using placeholder (qwen drift)",
                inst.agent_id,
            )
            # A4: sentinel type lets the roundtable loop recognise the
            # placeholder explicitly (isinstance) instead of sniffing
            # string prefixes; behaves as a plain str downstream.
            return _PlaceholderResponse(
                f"[placeholder — agent {inst.agent_id} did work via "
                f"tool_use but emitted no final text (qwen drift). "
                f"Check git log of agent workspace for actual changes.]"
            )
        except Exception:
            logger.warning(
                "ask_agent failed for %s",
                inst.agent_id, exc_info=True,
            )
            return None

    # ------------------------------------------------------------------
    # Phase 1: Preparation
    # ------------------------------------------------------------------

    def _emit_prep_step(self, title: str, desc: str) -> None:
        """Surface one deterministic acceptance-prep step to the
        AcceptanceDrawer's Act 1.

        Routed through ``sse_bridge.on_agent_status``'s ``[tool_call]``
        prefix handler, which publishes a ``tool_called`` event carrying
        ``node_id=accept-main`` and ``phase=acceptance_prep``. The frontend
        ``useAcceptanceData`` reducer turns each such event into a real
        ``prepEvents`` entry, replacing the previously hard-coded mock
        checklist in ``ActPrep``.

        Args:
            title (`str`):
                Short step name shown as the prep item title.
            desc (`str`):
                One-line detail shown to the right of the title.
        """
        self.sse.on_agent_status(
            self._ACCEPT_NODE,
            self._ACCEPT_AGENT,
            "working",
            message=f"[tool_call]{title}|{desc}",
            phase="acceptance_prep",
            inner_round=self.current_inner_round,
        )

    async def _run_prep_phase(
        self,
        cli_config: dict,
        file_list: str,
        artifact_desc: str,
        max_turns: int = 200,
    ) -> dict[str, Any]:
        """Analyze project and set up validation environment.

        Returns:
            Dict with keys: success (bool), summary (str),
            error (str, only when not success).
        """
        self.sse.on_agent_status(
            self._ACCEPT_NODE, self._ACCEPT_AGENT, "working",
            message="验收准备：分析项目并搭建验证环境...",
            phase="acceptance_prep",
            inner_round=self.current_inner_round,
        )

        # v105 P4.13: reuse prep summary across rounds when present
        _cached = _read_prep_cache(
            getattr(self, "_shared_dir", None),
        )
        if _cached and _cached.get("summary"):
            logger.info(
                "Acceptance prep: reusing cached summary "
                "(written_at=%s)",
                _cached.get("written_at", "?"),
            )
            self._emit_prep_step("复用准备结果", "上一轮验证环境可复用")
            return {
                "success": True,
                "summary": _cached["summary"],
                "usage": _cached.get("usage", {}),
            }

        # ── Deterministic pre-steps ────────────────────────────────
        await self._auto_install_deps()
        self._emit_prep_step("依赖安装", "项目依赖已就绪")
        playwright_status = await self._check_playwright()
        self._emit_prep_step("Playwright 就绪", "浏览器驱动已就位")
        if self._all_service_urls:
            self._emit_prep_step(
                "服务连通", f"{len(self._all_service_urls)} 个服务运行中"
            )
        elif self._service_url:
            self._emit_prep_step("服务连通", "服务运行中")

        # ── LLM-driven prep ───────────────────────────────────────
        # Prep installs validation tools ONLY. Service startup is
        # handled by the orchestrator before this phase.
        prep_prompt = (
            "You are a QA environment engineer. Your ONLY job is to "
            "install validation tools needed for acceptance testing. "
            "Do NOT start services, modify code, or rebuild the project.\n\n"
            f"## Original Requirement\n\n{self.requirement}\n\n"
        )
        if artifact_desc:
            prep_prompt += f"## Project Type\n\n{artifact_desc}\n\n"
        prep_prompt += (
            f"## Files in Project\n\n{file_list}\n\n"
        )
        if self._all_service_urls:
            svc_lines = [
                f"- **{svc['name']}**: {svc['url']}"
                for svc in self._all_service_urls
            ]
            prep_prompt += (
                "## Running Services\n\n"
                "The following services are **ALREADY running**. "
                "Do NOT kill, restart, or modify them.\n"
                + "\n".join(svc_lines) + "\n\n"
            )
        elif self._service_url:
            prep_prompt += (
                f"## Running Service\n\n"
                f"The service is ALREADY running at **{self._service_url}**. "
                f"Do NOT kill, restart, or modify it.\n"
                f"Verify with: `curl -sf {self._service_url}`\n\n"
            )
        # Inject raw manifest content so prep agent can discover ports
        if self._raw_manifests:
            prep_prompt += "## Agent Startup Manifests（原始内容）\n\n"
            prep_prompt += (
                "以下是各 Agent 写的启动配置文件原始内容。"
                "格式不固定，请自行理解并从中提取端口、启动命令、"
                "健康检查路径等信息。\n\n"
            )
            for m in self._raw_manifests:
                prep_prompt += f"**{m['path']}**:\n```json\n{m['content'][:2000]}\n```\n\n"

        prep_prompt += (
            "## Your Task\n\n"
            "### Step 1: Identify project type\n"
            "Read key files (package.json, requirements.txt, etc.) "
            "to understand the tech stack.\n\n"
            "### Step 2: Install validation tools\n"
            + playwright_status
            + "\nIf you need additional testing packages, use China mirrors:\n"
            "```bash\n"
            "npm config set registry https://registry.npmmirror.com\n"
            "export PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple\n"
            "```\n\n"
            "**Rules**:\n"
            "- Project dependencies are already installed.\n"
            "- Only install VALIDATION tools (test runners, assertion libs).\n"
            "- Do NOT modify any project files.\n"
            "- Do NOT start or restart services.\n"
            "- Do NOT use cat > / echo > / mv to write files.\n"
            "- pip must include `--break-system-packages`\n\n"
            "### Step 3: Verify readiness\n"
        )
        if self._all_service_urls:
            verify_cmds = " && ".join(
                f'curl -sf {svc["url"]} >/dev/null && echo "{svc["name"]} OK"'
                for svc in self._all_service_urls
            )
            prep_prompt += (
                f"Verify all services: `{verify_cmds}`\n\n"
            )
        elif self._service_url:
            prep_prompt += (
                f"Run `curl -sf {self._service_url}` to confirm "
                "the service is reachable.\n\n"
            )
        else:
            prep_prompt += (
                "Check if any service is already running on common ports "
                "(3000, 5173, 8080).\n\n"
            )
        prep_prompt += (
            "## Output\n\n"
            "```\n"
            "PREP_COMPLETE\n"
            "- Project type: <type>\n"
            "- Validation tools: <installed list>\n"
            "- Service reachable: <yes/no>\n"
            "```\n\n"
            "If validation tools cannot be installed:\n"
            "```\n"
            "PREP_FAILED\n"
            "- Error: <what failed>\n"
            "```\n"
        )

        try:
            from claude_runner import ClaudeRunner
            runner = ClaudeRunner(sse=self.sse)
            result = await runner.run(
                prep_prompt,
                cwd=self.workspace.repo_dir,
                model=cli_config.get("model", ""),
                max_turns=max_turns, idle_timeout=300,
                api_key=cli_config.get("anthropic_api_key", ""),
                base_url=cli_config.get("anthropic_base_url", ""),
                phase="acceptance-prep",
                disable_thinking=cli_config.get("disable_thinking", False),
                sse_node=self._ACCEPT_NODE,
                sse_agent=self._ACCEPT_AGENT,
                sse_phase="acceptance_prep",
                sse_inner_round=self.current_inner_round,
            )
            prep_text = result.text
            prep_rc = result.return_code

            # ── Circuit breaker retry: loop → restart with context ──
            if result.loop_detected:
                logger.warning(
                    "Prep loop detected (%s), retrying with corrective context",
                    result.loop_reason,
                )
                retry_prompt = (
                    prep_prompt
                    + "\n\n⚠️ PREVIOUS ATTEMPT FAILED — you were stuck "
                    "in a loop. Context:\n"
                    + (prep_text or "")[-300:]
                    + "\n\nYou MUST use a COMPLETELY DIFFERENT approach. "
                    "If an installation hung, skip it and use what's "
                    "already available (curl, node built-ins, etc.).\n"
                )
                result = await runner.run(
                    retry_prompt,
                    cwd=self.workspace.repo_dir,
                    model=cli_config.get("model", ""),
                    max_turns=0, idle_timeout=300,
                    api_key=cli_config.get("anthropic_api_key", ""),
                    base_url=cli_config.get("anthropic_base_url", ""),
                    phase="acceptance-prep-retry",
                    disable_thinking=cli_config.get("disable_thinking", False),
                    sse_node=self._ACCEPT_NODE,
                    sse_agent=self._ACCEPT_AGENT,
                    sse_phase="acceptance_prep",
                    sse_inner_round=self.current_inner_round,
                )
                prep_text = result.text
                prep_rc = result.return_code
        except Exception as exc:
            logger.warning("Acceptance prep failed: %s", exc)
            return {
                "success": False,
                "summary": "",
                "error": f"Prep phase exception: {exc}",
            }

        # ── Parse result ──────────────────────────────────────────
        if prep_text and "PREP_COMPLETE" in prep_text:
            idx = prep_text.index("PREP_COMPLETE")
            summary = prep_text[idx:idx + 500]
            logger.info("Acceptance prep OK: %s", summary[:200])
            # v105 P4.13: cache first-round prep for reuse
            _write_prep_cache(
                getattr(self, "_shared_dir", None),
                summary, result.usage,
            )
            return {"success": True, "summary": summary, "usage": result.usage}

        # Prep failed or didn't finish
        error = ""
        if prep_text and "PREP_FAILED" in prep_text:
            idx = prep_text.index("PREP_FAILED")
            error = prep_text[idx:idx + 500]
        elif prep_text:
            # LLM didn't output marker — use tail as error context
            error = prep_text[-500:]
        else:
            error = "Prep produced no output (timeout or crash)"

        logger.warning("Acceptance prep FAILED: %s", error[:200])
        return {"success": False, "summary": "", "error": error, "usage": result.usage if 'result' in dir() else {}}

    async def _auto_install_deps(self) -> None:
        """Detect project type and install dependencies automatically.

        Supports: npm/yarn/pnpm (Node.js), pip (Python), bundler (Ruby).
        Runs before the LLM prep phase to ensure a reliable baseline.

        Note: Only installs in the delivery root.  Multi-repo sub-
        directories (frontend/, backend/) are NOT rebuilt here — the
        orchestrator reuses build artifacts from agent workspaces.
        """
        repo_dir = self.workspace.repo_dir
        steps: list[str] = []

        # Detect and install based on manifest files
        _MIRROR = "--registry https://registry.npmmirror.com"
        manifests = {
            "package-lock.json": f"npm ci --ignore-scripts {_MIRROR} 2>/dev/null || npm install --ignore-scripts {_MIRROR} 2>/dev/null || true",
            "yarn.lock": "yarn install --frozen-lockfile 2>/dev/null || true",
            "pnpm-lock.yaml": "pnpm install --frozen-lockfile 2>/dev/null || true",
            "package.json": f"npm install --ignore-scripts {_MIRROR} 2>/dev/null || true",
            "requirements.txt": "pip3 install --break-system-packages -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt 2>/dev/null || true",
            "Pipfile": "pip3 install --break-system-packages pipenv 2>/dev/null && pipenv install 2>/dev/null || true",
            "Gemfile": "bundle install 2>/dev/null || true",
        }
        for manifest, cmd in manifests.items():
            path = os.path.join(repo_dir, manifest)
            if os.path.exists(path):
                steps.append(cmd)
                break  # Use the most specific match

        if not steps:
            return

        script = " && ".join(steps)
        try:
            proc = await asyncio.create_subprocess_shell(
                script,
                cwd=repo_dir,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await proc.wait()
            logger.info("Auto-install deps done (rc=%s)", proc.returncode)
        except Exception as exc:
            logger.warning("Auto-install deps failed: %s", exc)

    async def _check_playwright(self) -> str:
        """Deterministic check: is Playwright + Chromium available?

        Runs the image's global Playwright CLI and module by absolute path,
        then performs a quick browser launch test against the image's browser
        cache.  Returns a prompt snippet telling the LLM exactly what is
        available so it does NOT waste turns installing.
        """
        # Ensure we find the globally-installed Playwright + browsers
        pw_env = {
            **os.environ,
            "PLAYWRIGHT_BROWSERS_PATH": _PLAYWRIGHT_BROWSERS_PATH,
            "NODE_PATH": "/usr/local/lib/node_modules",
        }

        # Create chrome symlink so @playwright/mcp can find chromium.
        # MCP's default channel is "chrome" which looks for
        # /opt/google/chrome/chrome.  We symlink it to our chromium.
        # NOTE: This MUST be done here (in Python) because start.sh's
        # code bundle overlay runs before exec python3, and the new
        # start.sh is never re-executed.
        import glob as _glob
        if not os.path.isfile("/opt/google/chrome/chrome"):
            chrome_bins = _glob.glob(
                f"{_PLAYWRIGHT_BROWSERS_PATH}/"
                "chromium-*/chrome-linux*/chrome"
            )
            if not chrome_bins:
                chrome_bins = _glob.glob(
                    f"{_PLAYWRIGHT_BROWSERS_PATH}/*/chrome"
                )
            if chrome_bins:
                chrome_bin = chrome_bins[0]
                try:
                    os.makedirs("/opt/google/chrome", exist_ok=True)
                    if os.path.lexists("/opt/google/chrome/chrome"):
                        os.unlink("/opt/google/chrome/chrome")
                    os.symlink(chrome_bin, "/opt/google/chrome/chrome")
                    logger.info(
                        "Chrome symlink: /opt/google/chrome/chrome -> %s",
                        chrome_bin,
                    )
                except OSError as exc:
                    # node user may not have perms, try sudo
                    try:
                        _sub = await asyncio.create_subprocess_shell(
                            f"sudo mkdir -p /opt/google/chrome && "
                            f"sudo ln -sf {chrome_bin} "
                            f"/opt/google/chrome/chrome",
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                        )
                        await asyncio.wait_for(
                            _sub.communicate(), timeout=5,
                        )
                        logger.info(
                            "Chrome symlink (sudo): "
                            "/opt/google/chrome/chrome -> %s",
                            chrome_bin,
                        )
                    except Exception:
                        logger.warning(
                            "Failed to create chrome symlink: %s", exc,
                        )

        # Pin all Playwright packages to the Docker image's version
        # to avoid chromium revision mismatches.  The image has
        # playwright@1.58.2 + chromium-1208; any newer version would
        # expect chromium-1217+ which doesn't exist.
        _PW_VERSION = "1.58.2"

        try:
            _check = await asyncio.create_subprocess_exec(
                "npm", "list", "-g", "@playwright/mcp",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=pw_env,
            )
            await asyncio.wait_for(_check.communicate(), timeout=10)
            if _check.returncode != 0:
                logger.info(
                    "Installing @playwright/mcp (pinned to pw %s)...",
                    _PW_VERSION,
                )
                # Install MCP with pinned playwright-core to match
                # the Docker image's chromium binary.
                _inst = await asyncio.create_subprocess_exec(
                    "npm", "install", "-g",
                    f"@playwright/mcp",
                    f"playwright-core@{_PW_VERSION}",
                    "--registry=https://registry.npmmirror.com",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=pw_env,
                )
                await asyncio.wait_for(_inst.communicate(), timeout=60)
                logger.info(
                    "@playwright/mcp installed (rc=%d)", _inst.returncode,
                )
        except Exception as exc:
            logger.warning("@playwright/mcp pre-install failed: %s", exc)

        # Safety net: symlink chromium dirs if any version mismatch
        self._fix_chromium_symlinks(pw_env)

        # 1. Check playwright CLI
        try:
            proc = await asyncio.create_subprocess_exec(
                _GLOBAL_NODE_BINARY,
                _GLOBAL_PLAYWRIGHT_CLI,
                "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=pw_env,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=15)
            pw_version = stdout.decode().strip()
        except Exception:
            pw_version = ""

        if not pw_version:
            logger.info("Playwright not available")
            return (
                "**Playwright is NOT available.** Use `curl` and `node` "
                "for validation. Do NOT try to install Playwright.\n"
            )

        # 2. Quick browser launch test
        test_script = (
            "const {chromium}=require(process.argv[1]);"
            "(async()=>{"
            "try{const b=await chromium.launch({headless:true});"
            "await b.close();console.log('OK')}"
            "catch(e){console.log('FAIL:'+e.message.split('\\n')[0])}"
            "})();"
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                _GLOBAL_NODE_BINARY,
                "-e",
                test_script,
                _GLOBAL_PLAYWRIGHT_MODULE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=pw_env,
            )
            stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=30)
            browser_ok = stdout.decode().strip().startswith("OK")
        except Exception:
            browser_ok = False

        if browser_ok:
            logger.info("Playwright %s + Chromium: OK", pw_version)
            return (
                f"**Playwright {pw_version} + Chromium are pre-installed "
                f"and verified working.** Do NOT install or reinstall them. "
                f"Use them directly:\n"
                f"```bash\n"
                f"# REQUIRED env vars for using pre-installed Playwright:\n"
                f"export PLAYWRIGHT_BROWSERS_PATH=/opt/playwright-browsers\n"
                f"export NODE_PATH=/usr/local/lib/node_modules\n"
                f"```\n"
                f"```javascript\n"
                f"const {{ chromium }} = require('playwright');\n"
                f"const browser = await chromium.launch({{ headless: true }});\n"
                f"```\n"
                f"**CRITICAL**: Do NOT run `npx playwright install`, "
                f"`npm install playwright`, or any install command for "
                f"Playwright. Do NOT call `mcp__playwright__browser_install` "
                f"— browsers are ALREADY installed and working.\n"
            )
        else:
            logger.warning(
                "Playwright %s found but Chromium launch failed", pw_version,
            )
            return (
                f"**Playwright {pw_version} is installed but Chromium "
                f"cannot launch** (missing system libraries). "
                f"Use `curl` and `node` for validation instead. "
                f"Do NOT try to install Chromium — it will fail.\n"
            )

    @staticmethod
    def _fix_chromium_symlinks(pw_env: dict[str, str]) -> None:
        """Symlink pre-installed chromium dirs to the revision expected
        by the MCP-bundled playwright-core.

        @playwright/mcp bundles its own playwright-core which may
        expect a different chromium revision (e.g. 1217) than the one
        baked into the Docker image (e.g. 1208).  Downloading the new
        revision often fails in China VPC (npmmirror doesn't mirror
        alpha-channel builds).  Instead, we create symlinks from the
        expected revision dirs to the existing ones — the chromium
        binary is ABI-compatible across minor revisions.
        """
        import glob
        import json

        browsers_dir = pw_env.get(
            "PLAYWRIGHT_BROWSERS_PATH", "/opt/playwright-browsers",
        )
        # Check all playwright-core installations for expected revisions
        candidate_paths = [
            "/usr/local/lib/node_modules/@playwright/mcp/"
            "node_modules/playwright-core/browsers.json",
            "/usr/local/lib/node_modules/playwright-core/browsers.json",
            "/usr/local/lib/node_modules/playwright/"
            "node_modules/playwright-core/browsers.json",
        ]
        data = None
        for p in candidate_paths:
            if os.path.exists(p):
                try:
                    with open(p) as f:
                        data = json.load(f)
                    break
                except Exception:
                    continue
        if not data:
            return

        # Find existing chromium dirs (e.g. chromium-1208)
        existing: dict[str, str] = {}
        for d in glob.glob(os.path.join(browsers_dir, "chromium*")):
            if os.path.isdir(d) and not os.path.islink(d):
                # e.g. "chromium_headless_shell" from "chromium_headless_shell-1208"
                base = os.path.basename(d)
                parts = base.rsplit("-", 1)
                if len(parts) == 2:
                    existing[parts[0]] = d

        for browser in data.get("browsers", []):
            name = browser.get("name", "").replace("-", "_")
            rev = browser.get("revision", "")
            if "chromium" not in name or not rev:
                continue
            expected = os.path.join(browsers_dir, f"{name}-{rev}")
            if os.path.exists(expected):
                continue
            # Find a real dir with the same prefix
            if name in existing:
                try:
                    os.symlink(existing[name], expected)
                    logger.info(
                        "Chromium symlink: %s → %s",
                        os.path.basename(expected),
                        os.path.basename(existing[name]),
                    )
                except OSError:
                    pass

    # ------------------------------------------------------------------
    # Deterministic browser evidence capture
    # ------------------------------------------------------------------

    async def _capture_browser_evidence(self) -> str:
        """Capture screenshots + page content using Playwright.

        Runs a deterministic Node.js script (no LLM involved) to:
        1. Open each service URL in headless Chromium
        2. Wait for page load + JS execution
        3. Take a screenshot
        4. Extract page title, text content, console errors

        Returns a markdown-formatted evidence string for the LLM.
        """
        if not self._service_url:
            return ""

        urls = [self._service_url]
        repo_dir = self.workspace.repo_dir
        evidence_dir = os.path.join(repo_dir, ".acceptance_evidence")
        os.makedirs(evidence_dir, exist_ok=True)

        script = f"""
const {{ chromium }} = require('playwright');
(async () => {{
    const results = [];
    const browser = await chromium.launch({{ headless: true }});
    const urls = {json.dumps(urls)};

    for (const url of urls) {{
        const page = await browser.newPage();
        const consoleMessages = [];
        page.on('console', msg => {{
            if (msg.type() === 'error') consoleMessages.push(msg.text());
        }});

        try {{
            await page.goto(url, {{ waitUntil: 'networkidle', timeout: 15000 }});
            // Wait extra for JS to render
            await page.waitForTimeout(3000);

            const title = await page.title();
            const bodyText = await page.evaluate(() =>
                document.body ? document.body.innerText.substring(0, 2000) : '(empty body)'
            );
            const screenshot = '{evidence_dir}/page_' + urls.indexOf(url) + '.png';
            await page.screenshot({{ path: screenshot, fullPage: true }});

            results.push({{
                url, title, bodyText,
                screenshot,
                consoleErrors: consoleMessages,
                status: 'ok'
            }});
        }} catch (e) {{
            results.push({{
                url, error: e.message, status: 'error',
                consoleErrors: consoleMessages
            }});
        }}
        await page.close();
    }}
    await browser.close();
    console.log(JSON.stringify(results, null, 2));
}})();
"""
        script_path = os.path.join(evidence_dir, "_capture.cjs")
        with open(script_path, "w") as f:
            f.write(script)

        env = {
            **os.environ,
            "PLAYWRIGHT_BROWSERS_PATH": "/opt/playwright-browsers",
            "NODE_PATH": "/usr/local/lib/node_modules",
        }

        try:
            proc = await asyncio.create_subprocess_exec(
                "node", script_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=repo_dir,
                env=env,
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=60,
            )

            if proc.returncode != 0:
                logger.warning(
                    "Browser evidence capture failed (rc=%d): %s",
                    proc.returncode,
                    stderr.decode("utf-8", errors="replace")[:300],
                )
                return ""

            results = json.loads(stdout.decode("utf-8"))
            logger.info(
                "Browser evidence captured: %d page(s)",
                len(results),
            )

            # Format as markdown for the LLM
            parts = []
            for r in results:
                parts.append(f"### Page: {r['url']}\n")
                if r["status"] == "ok":
                    parts.append(f"- **Title**: {r.get('title', '(none)')}\n")
                    parts.append(
                        f"- **Screenshot**: saved to `{r.get('screenshot')}`\n"
                    )
                    body = r.get("bodyText", "")[:1000]
                    parts.append(
                        f"- **Page content** (first 1000 chars):\n"
                        f"```\n{body}\n```\n"
                    )
                    errs = r.get("consoleErrors", [])
                    if errs:
                        parts.append(
                            f"- **Console errors** ({len(errs)}):\n"
                        )
                        for e in errs[:5]:
                            parts.append(f"  - `{e[:200]}`\n")
                    else:
                        parts.append("- **Console errors**: none ✅\n")
                else:
                    parts.append(
                        f"- **Error**: {r.get('error', 'unknown')}\n"
                    )

            return "".join(parts)

        except asyncio.TimeoutError:
            logger.warning("Browser evidence capture timed out (60s)")
            return ""
        except Exception as exc:
            logger.warning("Browser evidence capture error: %s", exc)
            return ""

    # ------------------------------------------------------------------
    # Phase 2: Validation
    # ------------------------------------------------------------------

    async def _run_validation_phase(
        self,
        cli_config: dict,
        file_list: str,
        artifact_desc: str,
        requirements_block: str,
        prep_summary: str,
    ) -> str:
        """Run three-phase validation: code review, API testing, UX.

        Code and API validation run in parallel, then UX runs alone
        (it needs exclusive access to the headless browser).

        Returns:
            Merged validation report text from all three phases.

        Raises:
            asyncio.TimeoutError: If validation times out.
        """
        # ── P4: mechanically verify registered action evidence ───
        # Runs for every artifact type (an inspection document round
        # may still perform actions). Results feed the chunk critic
        # via _format_execution_evidence_block.
        try:
            await asyncio.to_thread(self._verify_execution_evidence)
        except Exception:
            logger.exception("[exec-evidence] verification crashed — "
                             "continuing without evidence")

        # ── P1: document artifact → content review only ──────────
        # Document deliveries (plans, reports, decks) have no server
        # to probe and no UI to drive; the api/ux phases would only
        # add noise. The document review report feeds the same
        # per-requirement scorer downstream (_score_via_tool_call).
        if (self.config.get("artifact_type") or "") == "document":
            self.sse.on_agent_status(
                self._ACCEPT_NODE, self._ACCEPT_AGENT, "working",
                message="文档类交付：开始内容审查验收...",
                phase="acceptance_prep",
                inner_round=self.current_inner_round,
            )
            doc_report = await self._run_document_validation(
                cli_config, file_list, artifact_desc,
                requirements_block, prep_summary,
            )
            self._ux_report_raw = ""
            self._api_report_raw = ""
            self._diagnosis_report_raw = ""
            return doc_report

        self.sse.on_agent_status(
            self._ACCEPT_NODE, self._ACCEPT_AGENT, "working",
            message="开始多阶段验收验证（代码审查 + API测试 + UX验证）...",
            phase="acceptance_prep",
            inner_round=self.current_inner_round,
        )

        # Inject Playwright env so Claude CLI subprocess can find it
        os.environ.setdefault(
            "PLAYWRIGHT_BROWSERS_PATH", "/opt/playwright-browsers",
        )
        os.environ.setdefault(
            "NODE_PATH", "/usr/local/lib/node_modules",
        )

        # ── Code and API validation run in parallel ──────────────
        code_task = asyncio.create_task(self._run_code_validation(
            cli_config, file_list, artifact_desc,
            requirements_block, prep_summary,
        ))
        api_task = asyncio.create_task(self._run_api_validation(
            cli_config, artifact_desc,
            requirements_block, prep_summary,
        ))
        code_report, api_report = await asyncio.gather(
            code_task, api_task,
        )

        # ── UX validation runs alone (exclusive Playwright) ─────
        ux_report = await self._run_ux_validation(
            cli_config, artifact_desc,
            requirements_block, prep_summary,
        )

        # ── Cross-diagnosis: if UX/API found issues, ─────────
        # ── ask code agent to trace root cause in source code ──
        diagnosis_report = ""
        _ux_has_issues = any(
            kw in (ux_report or "")
            for kw in ("空白", "未实现", "无法", "缺失", "不可用", "blank",
                       "empty", "not found", "占位")
        )
        _api_has_issues = any(
            kw in (api_report or "")
            for kw in ("404", "500", "502", "503", "ECONNREFUSED",
                       "timeout", "connection refused", "端口",
                       "unreachable", "不可达")
        )
        if (_ux_has_issues or _api_has_issues) and code_report:
            try:
                diagnosis_report = await self._run_cross_diagnosis(
                    cli_config, ux_report, api_report, file_list,
                )
            except Exception as exc:
                logger.warning(
                    "Cross-diagnosis failed: %s", exc,
                )

        # Store sub-reports on self so _recalculate_score and
        # action-item extraction can inspect the raw evidence.
        self._ux_report_raw = ux_report or ""
        self._api_report_raw = api_report or ""
        # Defect-driven fix round (layer ①) reads the raw cross-diagnosis
        # text off the validator to cluster failed reqs by root cause.
        self._diagnosis_report_raw = diagnosis_report or ""
        # v114-2 / P1 / 问题3: parse api_report into stats for the v113-B
        # diagnostic cap.  Priority chain:
        #   1. fenced ``api_results`` JSON block (free, deterministic)
        #   2. forced-tool_use extraction (qwen rarely emits the fenced
        #      block on its own — this recovers structure instead of
        #      collapsing to the lossy regex; same pattern as the ux
        #      verdict)
        #   3. regex mention scanner (last-resort降级)
        # ``self._api_results_endpoints`` is also stashed so the api
        # baseline (layer ④) can seed its replay from real structured
        # results.
        self._api_results_endpoints: list[dict] = []
        try:
            _structured = _parse_api_results_block(api_report or "")
            if _structured is not None:
                self._last_api_validation_stats = _structured
                logger.info(
                    "[P1] api_validation stats (fenced block): "
                    "total=%d errors=%d",
                    _structured.get("total", 0),
                    _structured.get("errors_404_500", 0),
                )
            else:
                _endpoints = await self._extract_api_results(
                    api_report or "", cli_config,
                )
                _tool_stats = (
                    _count_api_result_entries(_endpoints)
                    if _endpoints else None
                )
                if _tool_stats is not None:
                    self._api_results_endpoints = _endpoints or []
                    self._last_api_validation_stats = _tool_stats
                    logger.info(
                        "[P1] api_validation stats (forced tool_use): "
                        "total=%d errors=%d",
                        _tool_stats.get("total", 0),
                        _tool_stats.get("errors_404_500", 0),
                    )
                else:
                    self._last_api_validation_stats = (
                        _parse_api_validation_stats(api_report or "")
                    )
                    logger.warning(
                        "[P1] no api_results block or tool_use — regex "
                        "fallback: total=%d err_404_500=%d",
                        self._last_api_validation_stats.get("total", 0),
                        self._last_api_validation_stats.get(
                            "errors_404_500", 0,
                        ),
                    )
        except Exception as _e:
            logger.warning("[v114-2] api stats parse failed: %s", _e)
            self._last_api_validation_stats = {}

        # Layer ④: persist this round's successful GET endpoints as the
        # replay baseline for the *next* fix round.  Best-effort — a
        # write failure must not break acceptance.  问题8: fall back to the
        # contract's GET paths when the report yielded no endpoints.
        try:
            from orchestration._api_baseline import write_baseline
            write_baseline(
                api_report or "",
                structured_endpoints=self._api_results_endpoints,
                fallback_spec_path=self._contract_spec_path(),
            )
        except Exception as _bl_exc:  # noqa: BLE001
            logger.warning("[api-baseline] write skipped: %s", _bl_exc)

        # ── Merge reports ────────────────────────────────────────
        return self._merge_validation_reports(
            code_report, api_report, ux_report,
            diagnosis_report,
        )

    # ------------------------------------------------------------------
    # Sub-validation: Code Review
    # ------------------------------------------------------------------

    async def _run_code_validation(
        self,
        cli_config: dict,
        file_list: str,
        artifact_desc: str,
        requirements_block: str,
        prep_summary: str,
    ) -> str:
        """Code structure and quality review (no curl, no Playwright).

        Uses Read/Grep/Glob only.  Checks project structure, dependency
        completeness, code quality, and field naming consistency against
        the API contracts.

        Returns:
            Code review report text.
        """
        self.sse.on_agent_status(
            self._ACCEPT_NODE, self._ACCEPT_AGENT, "working",
            message="代码审查：分析项目结构与代码质量...",
            phase="acceptance_code",
            inner_round=self.current_inner_round,
        )

        # Load API contracts for field-naming cross-check
        _raw_contracts = self._load_contracts_section(max_chars=4000)
        _contracts_section = ""
        if _raw_contracts:
            _contracts_section = (
                "## API Contracts (Team Consensus)\n\n"
                "The team agreed on these API contracts during planning. "
                "Check that the code implementation matches these specs — "
                "field names, types, endpoint paths, and ports.\n\n"
                f"{_raw_contracts}\n\n"
            )

        prompt = (
            "你是一名代码审查工程师。你的任务是 **只读审查** 项目代码，"
            "评估其结构和质量。\n\n"
            "## 绝对规则\n\n"
            "⚠️ 工作区是 **只读的**（OS级强制）。\n"
            "- **只允许使用**: Read、Grep、Glob 工具\n"
            "- **严禁使用**: Bash（包括 curl）、Write、Edit\n"
            "- **严禁**: 启动/重启服务、修改任何文件\n"
            "- 如果发现问题，报告它们 — 不要修复\n\n"
            f"## 原始需求\n\n{self.requirement}\n\n"
        )
        if artifact_desc:
            prompt += f"## 项目类型\n\n{artifact_desc}\n\n"
        prompt += (
            f"## 待验证需求\n\n{requirements_block}\n\n"
            + _contracts_section
            + f"## 项目文件列表\n\n{file_list}\n\n"
            + self._build_reference_context()
            + "## 审查要点\n\n"
            "### 0. 技术栈判定原则\n"
            "- Delivery standards 中的「技术栈」是**建议**，不是硬性要求\n"
            "- 如果需求写 Vue3 但实际用 React 实现，只要功能完整且"
            "代码质量合格，**不应判 0 分**\n"
            "- 技术栈不匹配最多扣 10%，不能因此否定整个需求\n\n"
            "### 1. 项目结构完整性\n"
            "- 入口文件是否存在\n"
            "- 路由/控制器/模型等关键模块是否齐全\n"
            "- 配置文件是否完整\n\n"
            "### 2. 依赖完整性\n"
            "- package.json / requirements.txt 中声明的依赖是否与实际 import 一致\n"
            "- 是否有遗漏的依赖\n\n"
            "### 3. 代码质量\n"
            "- 是否存在明显的 bug 或逻辑错误\n"
            "- 错误处理是否完善\n"
            "- 是否有硬编码的配置值\n\n"
            "### 4. 前后端字段命名一致性\n"
            "- 前端请求的字段名是否与后端 API 期望的一致\n"
            "- 响应字段名是否与前端渲染代码匹配\n"
            "- 对照 API 契约验证\n\n"
            "## 输出\n\n"
            "用 **中文（简体中文）** 输出详细的代码审查报告，包含：\n"
            "1. 项目结构评估\n"
            "2. 依赖完整性检查结果\n"
            "3. 代码质量问题\n"
            "4. 字段命名一致性问题\n"
            "5. 改进建议\n\n"
            "技术术语和代码可以保留英文。\n"
        )

        from claude_runner import ClaudeRunner
        runner = ClaudeRunner(sse=self.sse)
        mcp_json = self._build_cli_mcp_config(phase="code-validation")
        result = await runner.run(
            prompt,
            cwd=self.workspace.repo_dir,
            model=cli_config.get("model", ""),
            max_turns=30, idle_timeout=300,
            mcp_config=mcp_json,
            api_key=cli_config.get("anthropic_api_key", ""),
            base_url=cli_config.get("anthropic_base_url", ""),
            phase="code-validation",
            disable_thinking=cli_config.get("disable_thinking", False),
            sse_node=self._ACCEPT_NODE,
            sse_agent=self._ACCEPT_AGENT,
            sse_phase="acceptance_code",
            sse_inner_round=self.current_inner_round,
        )
        self._code_validation_usage = result.usage
        return result.text

    # ------------------------------------------------------------------
    # Sub-validation: Document content review (P1)
    # ------------------------------------------------------------------

    async def _run_document_validation(
        self,
        cli_config: dict,
        file_list: str,
        artifact_desc: str,
        requirements_block: str,
        prep_summary: str,
    ) -> str:
        """Content review for document-type deliveries (no curl/Playwright).

        Read-only review of plans/reports/decks: per-requirement
        coverage, structure quality, factual spot-checks (via metaso
        search when mounted) and cross-file consistency. The report
        text feeds the standard per-requirement scorer downstream.

        Returns:
            Document review report text.
        """
        self.sse.on_agent_status(
            self._ACCEPT_NODE, self._ACCEPT_AGENT, "working",
            message="文档审查：内容覆盖、事实核查与一致性...",
            phase="acceptance_doc",
            inner_round=self.current_inner_round,
        )

        prompt = (
            "你是一名资深的专业文档评审专家。你的任务是 **只读评审** "
            "本项目交付的文档内容（方案/报告/计划/BP 等）。\n\n"
            "## 绝对规则\n\n"
            "⚠️ 工作区是 **只读的**（OS级强制）。\n"
            "- **只允许使用**: Read、Grep、Glob 工具，以及（若可用）"
            "`mcp__mcp-metaso__metaso_search` / `mcp__mcp-metaso__metaso_reader` "
            "联网搜索工具\n"
            "- **严禁使用**: Bash、Write、Edit\n"
            "- 如果发现问题，报告它们 — 不要修复\n\n"
            f"## 原始需求\n\n{self.requirement}\n\n"
        )
        if artifact_desc:
            prompt += f"## 项目类型\n\n{artifact_desc}\n\n"
        prompt += (
            f"## 待验证需求\n\n{requirements_block}\n\n"
            f"## 项目文件列表\n\n{file_list}\n\n"
            + self._build_reference_context()
            + "## 评审要点\n\n"
            "### 1. 逐需求内容覆盖\n"
            "- 对每条待验证需求，找到对应文档章节并评估是否实质性覆盖\n"
            "- 空洞的套话、占位符、\"待补充\"段落按未覆盖处理\n\n"
            "### 2. 结构与专业性\n"
            "- 文档结构是否完整（该类型文档的行业惯例章节是否齐全）\n"
            "- 论证是否有数据/依据支撑，还是纯主观断言\n\n"
            "### 3. 事实核查（抽查）\n"
            "- 抽取文档中 3-8 个关键事实性陈述（数字、市场规模、"
            "政策、竞品信息）\n"
            "- 若搜索工具可用，逐条联网核查并标注来源与结论"
            "（属实/存疑/错误）\n"
            "- 若搜索工具不可用，明确写明\"未联网核查\"，"
            "**严禁编造核查结论**\n\n"
            "### 4. 跨文件一致性\n"
            "- 同一数字/口径在不同文件（如 BP 与财务表）中是否一致\n"
            "- 结论与数据是否自洽\n\n"
            "## 输出\n\n"
            "用 **中文（简体中文）** 输出详细评审报告，按需求逐条给出"
            "覆盖情况与问题清单，再给出事实核查结果、一致性问题与"
            "改进建议。技术术语可保留英文。\n\n"
            "## 评分锚定（重要）\n\n"
            "对**每条需求**，在其小节末尾必须输出一行明确结论：\n"
            "`结论: 覆盖率 XX% | 通过/部分通过/未通过 | 一句话依据`\n\n"
            "严重度标定：\n"
            "- **未通过** 仅限：要求的内容模块缺失/空洞占位，或关键数字"
            "被核实为错误\n"
            "- 数据来源未标注、缺少引用日期、格式改进空间等属于"
            "**改进建议**，合计扣分不超过 20%，不构成'未通过'\n"
            "- 禁止在结论与评分矛盾的表述（如'通过评审'却在问题清单"
            "使用'高优先级问题'字样描述改进项——改进项一律标注"
            "'[改进建议]' 前缀）\n"
        )

        from claude_runner import ClaudeRunner
        runner = ClaudeRunner(sse=self.sse)
        mcp_json = self._build_cli_mcp_config(phase="doc-validation")
        result = await runner.run(
            prompt,
            cwd=self.workspace.repo_dir,
            model=cli_config.get("model", ""),
            max_turns=30, idle_timeout=300,
            mcp_config=mcp_json,
            api_key=cli_config.get("anthropic_api_key", ""),
            base_url=cli_config.get("anthropic_base_url", ""),
            phase="doc-validation",
            disable_thinking=cli_config.get("disable_thinking", False),
            sse_node=self._ACCEPT_NODE,
            sse_agent=self._ACCEPT_AGENT,
            sse_phase="acceptance_doc",
            sse_inner_round=self.current_inner_round,
        )
        self._code_validation_usage = result.usage
        return result.text

    # ------------------------------------------------------------------
    # Sub-validation: API Testing
    # ------------------------------------------------------------------

    async def _run_api_validation(
        self,
        cli_config: dict,
        artifact_desc: str,
        requirements_block: str,
        prep_summary: str,
    ) -> str:
        """API endpoint testing via curl (no source code reading).

        Tests each endpoint against the API contracts: request format,
        response format, status codes, auth flow, error handling.

        Returns:
            API test report text.
        """
        self.sse.on_agent_status(
            self._ACCEPT_NODE, self._ACCEPT_AGENT, "working",
            message="API 接口测试：逐个验证端点...",
            phase="acceptance_api",
            inner_round=self.current_inner_round,
        )

        # Build service URLs section
        svc_section = ""
        if self._all_service_urls or self._service_url:
            svc_lines = []
            if self._all_service_urls:
                for svc in self._all_service_urls:
                    svc_lines.append(
                        f"- **{svc['name']}**: {svc['url']}"
                    )
            elif self._service_url:
                svc_lines.append(f"- **service**: {self._service_url}")
            svc_section = (
                "## Running Services (VERIFIED — USE THESE)\n\n"
                "The following services are **already running** and "
                "verified healthy:\n"
                + "\n".join(svc_lines) + "\n\n"
                "**Rules**:\n"
                "- Do NOT start, restart, or rebuild any service\n"
                "- Use the URLs above directly with curl\n\n"
            )

        # Load API contracts — this is the primary test spec
        _raw_contracts = self._load_contracts_section(max_chars=6000)
        _contracts_section = ""
        if _raw_contracts:
            _contracts_section = (
                "## API Contracts (Team Consensus — TEST SPEC)\n\n"
                "The team agreed on these API contracts during planning. "
                "You MUST test **every endpoint** listed here.\n\n"
                f"{_raw_contracts}\n\n"
            )

        # A1: ledger path for the write-isolation protocol below; the
        # exemption pass (_load_acceptance_writes) reads the same path.
        _writes_ledger_path = os.path.join(
            self._shared_dir or "/workspace/shared",
            "acceptance_writes.json",
        )

        prompt = (
            "你是一名 API 测试工程师。你的任务是用 curl 对每个 API 端点进行"
            "实际的 HTTP 请求测试。\n\n"
            "## 绝对规则\n\n"
            "⚠️ 工作区是 **只读的**（OS级强制）。\n"
            "- **只允许使用**: Bash（仅限 curl 命令,以及按下方"
            "「写操作台账」要求写入台账文件）\n"
            "- **严禁使用**: Read、Grep、Glob（不能看源代码）\n"
            "- **严禁使用**: Write、Edit（不能修改文件）\n"
            "- **严禁**: 启动/重启服务\n"
            "- 你的工作是 **黑盒测试** — 只通过 HTTP 请求验证\n\n"
            f"## 原始需求\n\n{self.requirement}\n\n"
        )
        if artifact_desc:
            prompt += f"## 项目类型\n\n{artifact_desc}\n\n"
        prompt += svc_section
        if not svc_section:
            prompt += (
                "## 端口发现\n\n"
                "没有已知的服务 URL。先发现存活端口：\n"
                "```bash\n"
                "npx port-whisperer 2>/dev/null || "
                "ss -tlnp 2>/dev/null | grep LISTEN\n"
                "```\n"
                "对发现的端口逐个 `curl -sf http://localhost:{port}/` 测试。\n"
                "注意：$A2A_PORT 端口是系统进程，不要测试它。\n\n"
            )
        if self._raw_manifests:
            prompt += "## Agent 启动配置（参考）\n\n"
            for m in self._raw_manifests:
                prompt += f"**{m['path']}**:\n```json\n{m['content'][:1500]}\n```\n\n"
        if prep_summary:
            prompt += (
                f"## 环境准备（已完成）\n\n{prep_summary}\n\n"
            )
        prompt += (
            f"## 待验证需求\n\n{requirements_block}\n\n"
            + _contracts_section
            + "## 测试要点\n\n"
            "### 1. 逐个端点测试\n"
            "- 对照 API 契约，用 curl 测试每个端点\n"
            "- 包含正常请求和异常请求（缺少字段、错误格式等）\n\n"
            "### 2. 请求/响应格式验证\n"
            "- 请求 Content-Type 是否正确\n"
            "- 响应 JSON 结构是否与契约一致\n"
            "- 字段名和类型是否匹配\n\n"
            "### 3. 状态码验证\n"
            "- 成功请求返回正确的 2xx 状态码\n"
            "- 错误请求返回正确的 4xx/5xx 状态码\n"
            "- 认证失败返回 401/403\n\n"
            "### 4. 认证流程\n"
            "- 如果 API 需要认证，先测试认证端点获取 token\n"
            "- **重要**: 获取 token 后用 `export TOKEN=...` 保存到环境变量，"
            "后续所有 curl 用 `$TOKEN` 引用，**不要每次内联完整 token 字符串**\n"
            "- 用 token 访问受保护端点\n"
            "- 无 token 访问受保护端点应返回 401\n\n"
            "### 5. 错误处理\n"
            "- 发送畸形请求验证错误响应格式\n"
            "- 访问不存在的端点验证 404\n\n"
            "### 6. 写操作隔离协议（硬性要求）\n"
            "运行中的服务是**共享交付环境**,写测试不得破坏其中的既有数据。"
            "对**已存在记录**做写测试（PUT/PATCH/DELETE）时,二选一:\n"
            "- **先 GET 保存原始状态**（完整响应体）,写测试完成后立即把该"
            "记录**恢复为原始状态**,并 GET 复核恢复结果\n"
            "- 或改用临时记录: 先 POST 创建一条带 `__acctest__` 标记的"
            "临时记录,只对它做写测试,验证结束后 DELETE 删除\n"
            "- **严禁**把测试数据残留在既有记录上——名称、字段值、"
            "关联资源等被改动后都必须复原\n\n"
            "### 7. 写操作台账（强制,被后续验收消费）\n"
            "验证结束前,**必须**把所有执行过的变更类请求"
            "（POST/PUT/PATCH/DELETE）写入 "
            f"`{_writes_ledger_path}`:\n"
            "- 内容是一个 JSON 数组,每项格式:\n"
            "```json\n"
            '{"method": "PUT", "url": "/api/records/1", '
            '"resource": "记录标识或名称", '
            '"restored": true, "note": "已恢复原始字段"}\n'
            "```\n"
            "- `restored` 必须如实填写: 已恢复原状（或临时记录已删除）"
            "填 true,否则填 false\n"
            "- **即使没有任何写操作,也必须写入空数组 `[]`**\n"
            "- 该文件位于共享目录,不受工作区只读限制,用 Bash 写入即可\n\n"
            # Round 12cfc381: a write endpoint answered {"success": true}
            # while the read endpoint's envelope for the same resource
            # diverged; contract-check only matched path/method, so the
            # mismatch survived to manual review. Force a read-back after
            # every mutating call.
            "### 8. 写后重读一致性（硬性要求）\n"
            "每个变更类请求（POST/PUT/PATCH/DELETE）拿到成功响应后,"
            "**必须立即 GET 重读**受影响的资源,核对变更确实生效:\n"
            "- 更新类请求 → GET 重读应看到**新值已写入**;"
            "删除类请求 → GET 重读应表明该条目**不再存在**"
            "（404 或已从清单中消失）\n"
            "- 写接口**仅返回** `{\"success\": true}` 一类确认对象、"
            "而 GET 重读发现状态**未变** → 该端点**判定失败**,"
            "并在报告中注明「写后读不一致」\n"
            "- 写接口响应体与读接口**同一资源**的结构不一致"
            "（如写返回确认对象、读返回完整资源或清单）时,"
            "**必须**在报告中列出该差异,供前端对照处理响应格式\n\n"
            "## 输出\n\n"
            "用 **中文（简体中文）** 输出详细的 API 测试报告，包含：\n"
            "1. 每个端点的测试结果（请求、响应、状态码）\n"
            "2. 通过/失败统计\n"
            "3. 发现的问题及具体错误信息\n"
            "4. 修复建议\n\n"
            "技术术语和代码可以保留英文。\n\n"
            "## 状态码清单（强制末尾，被自动解析）\n\n"
            "报告**末尾必须**附一段名为 `### 状态码清单` 的小节,"
            "逐行列出你测过的每一个端点,使用以下格式 (验收会用正则抓):\n"
            "```\n"
            "API: <METHOD> <path> → <status>\n"
            "```\n"
            "例如:\n"
            "```\n"
            "### 状态码清单\n"
            "API: GET /api/health → 200\n"
            "API: POST /api/auth/login → 401\n"
            "API: GET /api/courses → 200\n"
            "API: GET /api/missing → 404\n"
            "```\n"
            "未提供该清单 = api_validation 统计为 0,"
            "会被验收识别为信号缺失。\n\n"
            "## 结构化结果块（强制，机器解析优先）\n\n"
            "在上面的状态码清单之后,**再附一个** ```api_results 代码块,"
            "内容是一个 JSON 数组,逐个端点给出你**实测**到的结果。"
            "每条记录**必须**同时给出 `status`(实测状态码)和 "
            "`expected_status`(该次调用**预期**的状态码)。\n"
            "- 正向测试(正常请求):expected_status 写预期的 2xx(如 200/201/204)。\n"
            "- 负向测试(故意测错误处理,如删除不存在的 id、非法 payload、"
            "无 token 访问受保护端点):expected_status 写你**预期命中**的错误码"
            "(如 404/400/401/422)。\n"
            "验收按 `status != expected_status` 判失败,所以**预期内的 4xx "
            "不会被算作错误**——请如实填写 expected_status,不要漏。\n"
            "验收会**优先**用这个块做确定性统计,只有缺失时才回退正则扫描散文。"
            "**不要**把叙述里提到的状态码(如\"修复了那个 500\")当成实测结果写进来,"
            "只写你真的 curl 到的。\n"
            "```api_results\n"
            "[\n"
            '  {"method": "GET", "url": "/api/health", '
            '"status": 200, "expected_status": 200},\n'
            '  {"method": "POST", "url": "/api/auth/login", '
            '"status": 401, "expected_status": 401},\n'
            '  {"method": "DELETE", "url": "/api/courses/999999", '
            '"status": 404, "expected_status": 404}\n'
            "]\n"
            "```\n"
            "上例三条都算**通过**(实测==预期),errors=0。\n\n"
            # Tail anchor against qwen tool-call drift (2026-07-22, 同族
            # 于 _ask_agent 尾锚定 commit 35e1cc18)。v169 R1 api-validation
            # 只产出 3 个 text_chunks 报告残缺 — 模型停在最后一次 curl
            # tool call 不输出收尾。显式要求最后一步是完整文字报告。
            "## 结束方式（强制）\n\n"
            "结束前**必须**输出上述完整的文字报告(含状态码清单与 "
            "```api_results``` fenced JSON 块),**不得以工具调用(curl/Bash "
            "等)作为最后一步**。最后一步永远是你的中文报告文本。\n"
        )

        from claude_runner import ClaudeRunner
        runner = ClaudeRunner(sse=self.sse)
        mcp_json = self._build_cli_mcp_config(phase="api-validation")
        result = await runner.run(
            prompt,
            cwd=self.workspace.repo_dir,
            model=cli_config.get("model", ""),
            max_turns=30, idle_timeout=300,
            mcp_config=mcp_json,
            api_key=cli_config.get("anthropic_api_key", ""),
            base_url=cli_config.get("anthropic_base_url", ""),
            phase="api-validation",
            disable_thinking=cli_config.get("disable_thinking", False),
            sse_node=self._ACCEPT_NODE,
            sse_agent=self._ACCEPT_AGENT,
            sse_phase="acceptance_api",
            sse_inner_round=self.current_inner_round,
        )
        self._api_validation_usage = result.usage
        return result.text

    # ------------------------------------------------------------------
    # Sub-validation: UX Validation
    # ------------------------------------------------------------------

    async def _run_ux_validation(
        self,
        cli_config: dict,
        artifact_desc: str,
        requirements_block: str,
        prep_summary: str,
    ) -> str:
        """User experience validation via Playwright MCP (no source code).

        Navigates pages, takes screenshots, checks console errors,
        and tests interactive elements.

        Returns:
            UX validation report text.
        """
        self.sse.on_agent_status(
            self._ACCEPT_NODE, self._ACCEPT_AGENT, "working",
            message="UX 验证：使用 Playwright 进行用户体验测试...",
            phase="acceptance_ux",
            inner_round=self.current_inner_round,
        )

        # Build service URLs section
        svc_section = ""
        if self._all_service_urls or self._service_url:
            svc_lines = []
            if self._all_service_urls:
                for svc in self._all_service_urls:
                    svc_lines.append(
                        f"- **{svc['name']}**: {svc['url']}"
                    )
            elif self._service_url:
                svc_lines.append(f"- **service**: {self._service_url}")
            svc_section = (
                "## Running Services (VERIFIED — USE THESE)\n\n"
                "The following services are **already running** and "
                "verified healthy:\n"
                + "\n".join(svc_lines) + "\n\n"
                "**Rules**:\n"
                "- Do NOT start, restart, or rebuild any service\n"
                "- Use the URLs above directly with Playwright\n\n"
            )

        prompt = (
            "你是一名 UX 验证工程师。你的任务是用 Playwright 浏览器从"
            "**真实用户视角** 验证交付物的用户体验。\n\n"
            "## 绝对规则\n\n"
            "⚠️ 工作区是 **只读的**（OS级强制）。\n"
            "- **只允许使用**: Playwright MCP 工具（browser_navigate、"
            "browser_snapshot、browser_take_screenshot、"
            "browser_console_messages、browser_network_requests、"
            "browser_click、browser_type、"
            "browser_hover、browser_select_option、browser_evaluate）\n"
            "- **严禁调用**: `mcp__playwright__browser_install` — "
            "浏览器已预装，调用会导致超时挂起！\n"
            "- **严禁使用**: Read、Grep、Glob（不能看源代码）\n"
            "- **严禁使用**: Write、Edit、Bash\n"
            "- **严禁**: 启动/重启服务\n"
            "- 你是 **终端用户** — 只通过浏览器交互验证\n\n"
            "## 网络请求验证（P0.3 强制）\n\n"
            "**每次触发交互（click/type/submit）后**必须立刻调用 "
            "`mcp__playwright__browser_network_requests` 拿到请求列表。"
            "验收会 parse 这些请求，检查：\n"
            "- 是否命中 consensus contract 中声明的 API 路径\n"
            "- 是否存在可疑的 Mock 迹象（hardcoded /mock/*、data:image/*、"
            "本地 JSON 文件、跟 contract 完全不匹配的 URL）\n\n"
            "不调用 network_requests = UX 分数直接封顶 20%，"
            "因为无法证明前端真的跟后端对接。\n"
            "在最终 UX 报告里把你看到的关键请求**逐行列出**,以下两种格式**任意一种**都会被解析:\n"
            "```\n"
            "NETWORK: <method> <url> → <status>\n"
            "[<method>] <url> => [<status>]    (Playwright 原生格式,可以直接复制粘贴)\n"
            "```\n"
            "例如:\n"
            "```\n"
            "NETWORK: POST /api/apk/download → 200\n"
            "[GET] http://localhost:3000/api/points/balance => [404] Not Found\n"
            "```\n\n"
            f"## 原始需求\n\n{self.requirement}\n\n"
        )
        if artifact_desc:
            prompt += f"## 项目类型\n\n{artifact_desc}\n\n"
        prompt += svc_section
        if self._raw_manifests:
            # UX agent 不能用 Bash，但可以从 manifest 中知道端口
            ports = set()
            for m in self._raw_manifests:
                # 尝试提取端口号
                import re as _re
                for match in _re.findall(r'"port"\s*[:=]\s*(\d+)', m["content"]):
                    ports.add(int(match))
            if ports:
                port_urls = ", ".join(
                    f"http://localhost:{p}" for p in sorted(ports)
                )
                prompt += (
                    f"## 已知服务端口（来自 Agent 配置）\n\n"
                    f"尝试访问: {port_urls}\n\n"
                )
        if not svc_section:
            prompt += (
                "## 端口发现\n\n"
                "没有已知的服务 URL。尝试访问常见端口：\n"
                "http://localhost:3000, http://localhost:5173, "
                "http://localhost:8000, http://localhost:8004, "
                "http://localhost:8080\n\n"
            )
        if prep_summary:
            prompt += (
                f"## 环境准备（已完成）\n\n{prep_summary}\n\n"
            )
        prompt += (
            f"## 待验证需求\n\n{requirements_block}\n\n"
            "## 验证步骤（必须按顺序执行）\n\n"
            "对每个服务 URL 和主要页面，**必须** 执行以下步骤：\n\n"
            "**Step 1** (必须): "
            "`mcp__playwright__browser_navigate` → 打开服务 URL\n"
            "**Step 2** (必须): "
            "`mcp__playwright__browser_snapshot` → 获取页面结构，"
            "验证内容元素存在\n"
            "**Step 3** (必须): "
            "`mcp__playwright__browser_take_screenshot` → 保存视觉"
            "证据（UX 评分必须依据）\n"
            "**Step 4** (必须): "
            "`mcp__playwright__browser_console_messages` → 检查 "
            "JS 错误（**有任何 error = 扣分**）\n"
            "**Step 5**: "
            "`mcp__playwright__browser_click` / `browser_type` → "
            "测试交互功能（按钮、表单、主题切换等）\n\n"
            "⚠️ 跳过 Step 1-4 的任何一步 = UX 评分为 0%。\n"
            "截图是唯一被接受的视觉证据。\n\n"
            "## 检查要点\n\n"
            "### 1. 页面可访问性\n"
            "- 每个主要页面都能正常加载\n"
            "- 无白屏、无 404\n\n"
            "### 2. Console 错误检查（关键）\n"
            "- **有任何 JS console error = 该页面 UX 不及格**\n"
            "- 记录所有 console error 的完整信息\n\n"
            "### 3. 视觉完整性\n"
            "- 页面布局是否正确\n"
            "- 组件是否正常渲染\n"
            "- 响应式设计是否工作\n"
            "- **内容图片真伪**（需求含配图/hero 图/产品图/套图时必查）：\n"
            "  用 browser_evaluate 列出页面所有 <img> 的 src 与 naturalWidth，"
            "并检查 hero/产品卡等内容位是否为真实位图（png/jpg/webp 文件或 "
            "data:image 位图）。CSS 渐变、emoji 字符、内联 SVG 图形或空 src "
            "充当内容图 = **该条图片类需求判未完成**，在报告中明确列出。"
            "注意：icon/favicon/分割线用 SVG 是正常的，只查内容图。\n\n"
            "### 4. 交互功能\n"
            "- 按钮点击是否有响应\n"
            "- 表单提交是否工作\n"
            "- 导航链接是否正确跳转\n\n"
            "### 5. 每个主要页面截图\n"
            "- 对应用的每个主要页面/路由都截图\n"
            "- 截图是 UX 评分的必要证据\n\n"
            "## 输出\n\n"
            "用 **中文（简体中文）** 输出详细的 UX 验证报告，包含：\n"
            "1. 每个页面的访问结果和截图记录\n"
            "2. Console 错误汇总\n"
            "3. 交互功能测试结果\n"
            "4. 视觉问题和改进建议\n\n"
            "技术术语和代码可以保留英文。\n\n"
            # Tail anchor against qwen tool-call drift (2026-07-22, 同族
            # 于 _ask_agent 尾锚定 commit 35e1cc18)。模型概率性停在最后
            # 一次 Playwright tool call 不输出收尾报告。v113 协议前缀走
            # prepend,此锚定仍是 prompt 尾部,不破坏现有结构。
            "## 结束方式（强制）\n\n"
            "结束前**必须**输出上述完整的中文 UX 报告(含各页面结论、"
            "console 错误汇总与逐行 NETWORK 请求列表),**不得以工具调用"
            "(browser_* 等)作为最后一步**。最后一步永远是你的报告文字。\n"
        )

        # v113-A: prepend ux_validation_protocol skill directive
        _v113_skill_prefix = (
            "【v113 UX 验收协议硬约束】\n"
            "本次验收必须遵循 `ux_validation_protocol` skill "
            "(位于 `/opt/skills/ux_validation_protocol/`) 定义的三阶段协议：\n"
            "1. Phase 1 页面覆盖: 至少 browser_navigate 5 个关键页面 + "
            "每页 browser_take_screenshot + browser_console_messages\n"
            "2. Phase 2 交互流程: 按 `/workspace/shared/required-flows.json` "
            "(无则 `/opt/skills/ux_validation_protocol/required-flows-default.json`) "
            "逐个跑所有流程 — 每流程至少 1 browser_click/fill + 1 browser_network_requests\n"
            "3. Phase 3 自校验 MANDATORY: 结束前必须执行\n"
            "   `bash /opt/skills/ux_validation_protocol/scripts/check-ux-coverage.sh`\n"
            "   脚本要求 browser_click>=5, browser_network_requests>=3, browser_fill_form>=3\n"
            "未通过自校验 = verifier_incomplete,会被 v113 诊断式 cap 识别并触发重做。\n"
            "\n"
            "【路由测试约定】路由测试以应用内**实际可发现**的路由为准"
            "（页面导航链接、菜单入口、路由配置中声明的路径）。"
            "凭惯例自行拼出的 URL（如猜测某子区域应有的路径）若返回 404 "
            "或重定向到登录页,属于**可接受行为**,不得标记 blocking,"
            "也不得计为缺陷;只有**实际可达路由**上的白屏、崩溃、"
            "数据错误才可判 blocking。\n"
            "\n"
            # Round 12cfc381: a thumbnail fell back to a non-existent
            # placeholder path; asset integrity was only enforced for
            # content images, so the broken non-content image survived
            # to manual review.
            "【资源完整性（全页面,硬性）】已访问的**每个页面**都必须用 "
            "browser_evaluate 枚举全部 img 元素,记录 src 与 "
            "naturalWidth。任何 naturalWidth==0 的图片都必须记录"
            "（页面 + src）,**不限于内容图**——缩略图/头像/图标等"
            "一并检查:\n"
            "- 内容图 broken = 对应需求判 fail\n"
            "- 非内容图 broken = UX 扣分项,并列入改进建议\n"
            "- 数据字段缺失时回退引用**不存在的占位文件路径**"
            "（如 /placeholder-*.jpg 返回 404）,视同 broken\n"
            "\n"
            "【疑似测试残留】页面数据中出现明显的测试占位记录"
            "（名称含 test/示例/占位等字样,且与正常内容不符）时,"
            "在报告中单独列出「疑似测试残留待清理」清单,进入改进建议;"
            "**不直接扣分**,避免误伤正常业务用词。\n"
            "\n"
        )
        prompt = _v113_skill_prefix + prompt

        from claude_runner import ClaudeRunner
        runner = ClaudeRunner(sse=self.sse)
        mcp_json = self._build_cli_mcp_config(phase="ux-validation")

        async def _ux_raw_event(evt: dict) -> None:
            """Screenshot extraction for every UX-runner stream event."""
            self._capture_screenshots_from_evt(
                evt, node_id=self._ACCEPT_NODE, phase="acceptance_ux",
            )

        _kw = dict(
            cwd=self.workspace.repo_dir,
            model=cli_config.get("model", ""),
            # 100 turns: the full UX protocol (pages + interaction
            # flows + a network check per flow) scales with delivery
            # size — richer apps hit 80-90 turns (observed: round
            # 188e3a4e, three attempts at 88/79/81 all exhausted the
            # previous 60 budget → measurement_invalid; earlier rounds
            # exhausted 30 at 41-55 turns).  The checkpoint retry only
            # partially shrinks scope (qwen tends to re-verify), so the
            # single-run budget must cover a full pass.  The circuit
            # breaker previously masked all of this by killing the run
            # at ~turn 31.
            max_turns=100, idle_timeout=180,
            mcp_config=mcp_json,
            api_key=cli_config.get("anthropic_api_key", ""),
            base_url=cli_config.get("anthropic_base_url", ""),
            phase="ux-validation",
            disable_thinking=cli_config.get("disable_thinking", False),
            disallowed_tools=["mcp__playwright__browser_install"],
            sse_node=self._ACCEPT_NODE,
            sse_agent=self._ACCEPT_AGENT,
            sse_phase="acceptance_ux",
            sse_inner_round=self.current_inner_round,
            on_raw_event=_ux_raw_event,
        )
        result = await self._run_ux_with_checkpoint_retry(
            runner, prompt, _kw,
        )
        self._ux_tool_history = getattr(result, "tool_history", []) or []
        self._ux_validation_usage = result.usage
        return result.text

    async def _run_ux_with_checkpoint_retry(
        self,
        runner: Any,
        prompt: str,
        run_kwargs: dict,
    ) -> Any:
        """Run the UX validator with crash-resilient checkpoint retries.

        Three-state measurement (crash != low quality).  A crashed runner
        — circuit-breaker KILL (rc=-2), idle timeout (rc=-1) or a CLI
        error — returns a *truncated* report, not evidence of a bad
        delivery.  Feeding that truncation into scoring collapses ux to
        ~40 (50% weight) and sinks an otherwise-healthy project.  So retry
        up to twice, prefixing a checkpoint so the validator resumes from
        the flows it already verified instead of restarting and dying at
        the same spot.  On exhaustion, mark the measurement invalid via
        ``self._ux_measurement_valid`` so the caller can re-measure
        rather than downgrade.

        Args:
            runner (`Any`):
                A ``ClaudeRunner`` instance exposing ``async run()``.
            prompt (`str`):
                The base UX validation prompt.
            run_kwargs (`dict`):
                Keyword arguments forwarded to ``runner.run``.

        Returns:
            `Any`:
                The final ``RunResult`` (last attempt), whether or not it
                succeeded.
        """
        result = await runner.run(prompt, **run_kwargs)
        self._ux_measurement_valid = True
        self._ux_measurement_invalid_reason = ""
        _max_ux_retries = 2
        _attempt = 0
        while (
            getattr(result, "return_code", 0) != 0
            or getattr(result, "turn_count", 0) == 0
        ) and _attempt < _max_ux_retries:
            _attempt += 1
            logger.warning(
                "[ux-validation] runner unhealthy "
                "(rc=%s, turns=%s), retry %d/%d with checkpoint",
                getattr(result, "return_code", 0),
                getattr(result, "turn_count", 0),
                _attempt, _max_ux_retries,
            )
            _done = self._extract_completed_flows(result.text or "")
            _resume_prefix = ""
            if _done:
                _resume_prefix = (
                    "【断点续验】此前验证已完成以下页面/流程，"
                    "**不要重复**这些已验证项，从断点继续验证剩余项：\n"
                    + "\n".join(f"- ✅ {d}" for d in _done)
                    + "\n每验完一个 flow 立即丢弃该 flow 的 snapshot 内容，"
                    "不要在上下文里堆积 snapshot。\n\n"
                )
            result = await runner.run(_resume_prefix + prompt, **run_kwargs)

        if (
            getattr(result, "return_code", 0) != 0
            or getattr(result, "turn_count", 0) == 0
        ):
            self._ux_measurement_valid = False
            self._ux_measurement_invalid_reason = (
                f"ux-validation runner unhealthy after "
                f"{_max_ux_retries} retries "
                f"(final rc={getattr(result, 'return_code', 0)}, "
                f"turns={getattr(result, 'turn_count', 0)})"
            )
            logger.warning(
                "[ux-validation] measurement invalid: %s",
                self._ux_measurement_invalid_reason,
            )
        return result

    @staticmethod
    def _fmt_score_pct(score: Any) -> str:
        """Format an acceptance score as a percentage display string.

        Three-state safe: a ``measurement_invalid`` round carries
        ``score=None`` (never measured), which must render as ``"N/A"``
        rather than raising ``TypeError`` on ``None * 100``.

        Args:
            score (`Any`):
                The acceptance score — a 0..1 float, a 0..100 number, or
                ``None`` when the round was not measured.

        Returns:
            `str`:
                ``"N/A"`` for a non-numeric score, otherwise ``"<n>%"``.
        """
        if not isinstance(score, (int, float)):
            return "N/A"
        pct = int(score * 100) if score <= 1 else int(score)
        return f"{pct}%"

    @staticmethod
    def _extract_completed_flows(report: str) -> list[str]:
        """Extract already-verified page/flow names from a UX report.

        Used to build a checkpoint prefix when retrying a crashed UX
        validation run so the validator does not re-verify work it has
        already completed.  Lines carrying a ✅ / 通过 / 成功 marker are
        treated as completed items; the marker and surrounding noise are
        stripped to a short label.

        Args:
            report (`str`):
                Partial UX validation report text (possibly truncated).

        Returns:
            `list[str]`:
                De-duplicated list of completed-flow labels (max 20).
        """
        if not report:
            return []
        done: list[str] = []
        seen: set[str] = set()
        for line in report.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if not any(
                mark in stripped
                for mark in ("✅", "通过", "验证成功", "PASS")
            ):
                continue
            label = stripped.lstrip("-*# ").strip()
            for mark in ("✅", "通过", "验证成功", "PASS"):
                label = label.replace(mark, "").strip()
            label = label.strip("：: -")[:120]
            if label and label not in seen:
                seen.add(label)
                done.append(label)
            if len(done) >= 20:
                break
        return done

    # ------------------------------------------------------------------
    # Cross-diagnosis
    # ------------------------------------------------------------------

    async def _run_cross_diagnosis(
        self,
        cli_config: dict,
        ux_report: str,
        api_report: str,
        file_list: str,
    ) -> str:
        """Cross-diagnose UX/API issues by reading source code.

        When UX validation finds blank pages or missing components,
        this agent reads the entry files (App.tsx, router config,
        index.ts) to trace the root cause — e.g. components exist
        but aren't imported, routes aren't registered, etc.

        Returns:
            Diagnosis report with file:line root causes.
        """
        self.sse.on_agent_status(
            self._ACCEPT_NODE, self._ACCEPT_AGENT, "working",
            message="交叉诊断：分析 UX 问题的代码根因...",
            phase="acceptance_ux",
            inner_round=self.current_inner_round,
        )

        ux_summary = ux_report[:3000] if ux_report else ""
        api_summary = api_report[:2000] if api_report else ""

        prompt = (
            "你是一名诊断工程师。UX 验证和 API 测试发现了问题，"
            "你需要**读代码**找到根因。\n\n"
            "## UX 验证发现的问题\n\n"
            f"{ux_summary}\n\n"
            "## API 测试发现的问题\n\n"
            f"{api_summary}\n\n"
            f"## 项目文件列表\n\n{file_list}\n\n"
            "## 诊断任务\n\n"
            "对每个 UX/API 问题，执行以下步骤：\n\n"
            "1. **找入口文件**：Read main.tsx / App.tsx / index.ts\n"
            "2. **追踪 import 链路**：入口文件 → 路由配置 → 页面组件 → "
            "子组件。在哪一环断了？\n"
            "3. **检查路由注册**：React Router 的 routes 配置是否包含"
            "了所有页面？后端的 router/app 是否注册了所有路由文件？\n"
            "4. **检查 API 调用链**：前端的 httpClient/fetch 配置的 "
            "baseURL 是什么？是否能正确到达后端？\n\n"
            "## 输出格式（严格遵守）\n\n"
            "对每个问题输出：\n"
            "```\n"
            "问题：{UX/API 现象}\n"
            "根因：{文件路径}:{行号} — {具体问题描述}\n"
            "修复：{一句话修复指令}\n"
            "```\n\n"
            "只报告**代码层根因**，不要重复 UX 报告的现象描述。"
            "如果组件文件存在但未被导入，明确指出是哪个文件"
            "缺少哪行 import。\n"
        )

        from claude_runner import ClaudeRunner
        runner = ClaudeRunner(sse=self.sse)
        mcp_json = self._build_cli_mcp_config(phase="code-validation")
        result = await runner.run(
            prompt,
            cwd=self.workspace.repo_dir,
            model=cli_config.get("model", ""),
            # [v120-A] key mismatch — cli_config uses "anthropic_api_key"
            # (same as all other validation phases). Prior typo made
            # cross-diagnosis get empty api_key → "Not logged in" rc=1.
            api_key=cli_config.get("anthropic_api_key", ""),
            base_url=cli_config.get("anthropic_base_url", ""),
            max_turns=20,
            idle_timeout=180,
            phase="cross-diagnosis",
            mcp_config=mcp_json,
            disallowed_tools=["Bash", "Write", "Edit"],
            sse_node=self._ACCEPT_NODE,
            sse_agent=self._ACCEPT_AGENT,
            sse_phase="acceptance_scoring",
            sse_inner_round=self.current_inner_round,
        )
        return result.text if result else ""

    # ------------------------------------------------------------------
    # Merge validation reports
    # ------------------------------------------------------------------

    @staticmethod
    def _merge_validation_reports(
        code_report: str,
        api_report: str,
        ux_report: str,
        diagnosis_report: str = "",
    ) -> str:
        """Merge three sub-validation reports into a single text.

        Args:
            code_report: Code review report text.
            api_report: API test report text.
            ux_report: UX validation report text.

        Returns:
            Combined report with section headers.
        """
        parts = []
        parts.append("# 代码审查报告\n")
        parts.append(code_report.strip() if code_report else "(代码审查未产出报告)")
        parts.append("\n\n# API 接口测试报告\n")
        parts.append(api_report.strip() if api_report else "(API 测试未产出报告)")
        parts.append("\n\n# 用户体验验证报告\n")
        parts.append(ux_report.strip() if ux_report else "(UX 验证未产出报告)")
        if diagnosis_report:
            parts.append("\n\n# 交叉诊断报告（代码级根因）\n")
            parts.append(diagnosis_report.strip())
        return "\n".join(parts)

    # ------------------------------------------------------------------
    # MCP config for CLI runs
    # ------------------------------------------------------------------

    def _build_cli_mcp_config(self, phase: str = "acceptance") -> str:
        """Build MCP config JSON for CLI runs with reflection support.

        Mirrors the agent execution path
        (``ContainerOrchestrator._build_agent_mcp_config``): includes
        the **reflection** MCP server so that self-test / acceptance CLI
        processes have the same self-awareness and anti-loop capabilities
        as regular agents.

        Playwright is only included for phases that need browser access:
        ``ux-validation`` and ``acceptance-validation``.  Code review
        and API testing phases get reflection only.

        Returns:
            JSON string suitable for ``claude --mcp-config``.
        """
        servers: dict[str, Any] = {}

        # Inherit global MCP servers (from container MCP_CONFIG env)
        global_mcp = os.environ.get("MCP_CONFIG", "")
        if global_mcp:
            try:
                global_cfg = json.loads(global_mcp)
                servers.update(global_cfg.get("mcpServers", {}))
            except (json.JSONDecodeError, TypeError):
                pass

        # Reflection MCP — self-awareness, anti-loop, shared learnings
        servers["reflection"] = {
            "command": "python3",
            "args": ["-m", "reflection.server"],
            "env": {
                "AGENT_ID": phase,
                "SHARED_DIR": self._shared_dir or "/workspace/shared",
                "TASK_START_TIME": str(time.time()),
            },
        }

        # Playwright MCP — only for UX and legacy acceptance-validation
        _playwright_phases = {"ux-validation", "acceptance-validation"}
        if phase in _playwright_phases:
            # start.sh symlinks chromium → /opt/google/chrome/chrome
            # so MCP's default "chrome" channel finds our chromium.
            # --user-data-dir keeps profile in /tmp (always writable).
            servers["playwright"] = {
                "command": "npx",
                "args": [
                    "--no-install", "@playwright/mcp", "--headless",
                    "--user-data-dir", "/tmp/playwright-userdata",
                ],
                "env": {
                    "PLAYWRIGHT_BROWSERS_PATH": "/opt/playwright-browsers",
                    "NODE_PATH": "/usr/local/lib/node_modules",
                    "HOME": os.environ.get("HOME", "/home/node"),
                },
            }

        return json.dumps({"mcpServers": servers}, ensure_ascii=False)

    # ------------------------------------------------------------------
    # Claude CLI runner
    # ------------------------------------------------------------------

    async def _run_claude_cli(
        self,
        prompt: str,
        llm_config: dict,
        max_turns: int = 200,
        idle_timeout: int = 300,
        timeout: int = 0,
        sse_node: str = "",
        sse_agent: str = "",
        phase: str = "",
    ) -> tuple[str, int]:
        """Run Claude Code CLI and return (full_text, return_code).

        Args:
            prompt: The prompt to send to Claude CLI.
            llm_config: LLM configuration dict.
            max_turns: Max agentic turns for the CLI.
            idle_timeout: Kill process if no stdout for this many seconds.
            timeout: Hard timeout (0 = no hard timeout, use idle only).
            sse_node: SSE node identifier for status events.
            sse_agent: SSE agent name for status events.
            phase: Acceptance phase tag forwarded to SSE events.

        Returns:
            Tuple of (extracted text output, process return code).
        """
        cmd_parts = [
            "claude",
            "--print",
            "--verbose",
            "--output-format", "stream-json",
            "--include-partial-messages",
            "--max-turns", str(max_turns),
            "--dangerously-skip-permissions",
        ]
        model = llm_config.get("model", "")
        if model:
            cmd_parts.extend(["--model", model])

        # Attach reflection MCP — same self-awareness infra as agents
        mcp_json = self._build_cli_mcp_config(
            phase=sse_agent or "cli",
        )
        cmd_parts.extend(["--mcp-config", mcp_json])

        env = {**os.environ}
        if llm_config.get("anthropic_api_key"):
            env["ANTHROPIC_API_KEY"] = llm_config["anthropic_api_key"]
        if llm_config.get("anthropic_base_url"):
            env["ANTHROPIC_BASE_URL"] = llm_config["anthropic_base_url"]
        if llm_config.get("disable_thinking"):
            env["CLAUDE_CODE_DISABLE_THINKING"] = "1"

        # China VPC mirror env vars are set in the Dockerfile (ENV block)
        # and inherited by all subprocesses. No need to duplicate here.

        logger.info(
            "Claude CLI: max_turns=%d, timeout=%d, cwd=%s, model=%s, prompt_len=%d",
            max_turns, timeout, self.workspace.repo_dir,
            llm_config.get("model", ""), len(prompt),
        )

        proc = await asyncio.create_subprocess_exec(
            *cmd_parts,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self.workspace.repo_dir,
            env=env,
        )
        proc.stdin.write(prompt.encode("utf-8"))
        await proc.stdin.drain()
        proc.stdin.close()

        output_lines: list[str] = []
        text_chunks: list[str] = []
        _start_time = asyncio.get_event_loop().time()
        _last_activity = _start_time
        _turn_count = 0
        _tool_count = 0
        _loop_reason = ""
        _recent_window: list[dict] = []

        async def _read_stream() -> bytes:
            nonlocal _last_activity, _turn_count, _tool_count, _loop_reason
            stderr_chunks: list[bytes] = []

            async def _drain_stderr() -> None:
                try:
                    while True:
                        chunk = await asyncio.wait_for(
                            proc.stderr.read(4096), timeout=0.1
                        )
                        if not chunk:
                            break
                        stderr_chunks.append(chunk)
                except (asyncio.TimeoutError, Exception):
                    pass

            # Read in chunks instead of readline() to avoid
            # asyncio LimitOverrunError on large JSON lines.
            buf = b""
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    break
                _last_activity = asyncio.get_event_loop().time()
                buf += chunk
                while b"\n" in buf:
                    raw_line, buf = buf.split(b"\n", 1)
                    decoded = raw_line.decode("utf-8", errors="replace").rstrip()
                    if not decoded:
                        continue
                    output_lines.append(decoded)

                    try:
                        evt = json.loads(decoded)
                    except (json.JSONDecodeError, ValueError):
                        continue

                    # ── Observability: log each tool call ──
                    etype = evt.get("type", "")
                    if etype == "assistant" and "message" in evt:
                        msg = evt["message"]
                        for block in msg.get("content", []):
                            if block.get("type") == "tool_use":
                                _tool_count += 1
                                _turn_count += 1
                                name = block.get("name", "?")
                                desc = _format_tool_desc(
                                    name, block.get("input", {}),
                                )
                                elapsed = _last_activity - _start_time
                                logger.info(
                                    "[CLI turn %d] %s → %s (%.0fs)",
                                    _turn_count, name, desc[:120],
                                    elapsed,
                                )

                                # ── Real-time monitoring ──
                                self.sse.on_progress(
                                    phase="cli_activity",
                                    message=(
                                        f"[Turn {_turn_count}] "
                                        f"{name} → {desc[:100]} "
                                        f"({elapsed:.0f}s)"
                                    ),
                                )

                                # ── Circuit breaker ──
                                _recent_window.append({
                                    "name": name, "desc": desc,
                                })
                                if len(_recent_window) > _LOOP_WINDOW:
                                    _recent_window.pop(0)
                                is_loop, reason = _detect_loop(
                                    _recent_window,
                                )
                                if is_loop:
                                    _loop_reason = reason
                                    logger.warning(
                                        "Circuit breaker: %s "
                                        "(turn %d, %.0fs elapsed)",
                                        reason, _turn_count, elapsed,
                                    )
                                    self.sse.on_progress(
                                        phase="cli_activity",
                                        message=(
                                            f"⚠️ 循环检测: {reason}，"
                                            f"正在中断并换策略..."
                                        ),
                                    )
                                    proc.kill()
                                    await proc.wait()
                                    return b""

                            elif block.get("type") == "text":
                                text_chunks.append(block["text"])

                    if sse_node and sse_agent:
                        self._emit_sse(
                            evt, text_chunks, sse_node, sse_agent,
                            phase=phase,
                        )

            await _drain_stderr()
            await proc.wait()
            return b"".join(stderr_chunks)

        async def _idle_watchdog() -> None:
            """Kill process only when idle (no stdout) for too long."""
            nonlocal _last_activity
            check_count = 0
            while proc.returncode is None:
                await asyncio.sleep(30)
                idle = asyncio.get_event_loop().time() - _last_activity
                check_count += 1
                # Heartbeat every 2 minutes
                if check_count % 4 == 0:
                    elapsed = asyncio.get_event_loop().time() - _start_time
                    logger.info(
                        "[CLI heartbeat] %.0fs elapsed, %d turns, "
                        "%d tools, idle=%ds/%ds",
                        elapsed, _turn_count, _tool_count,
                        int(idle), idle_timeout,
                    )
                if idle >= idle_timeout:
                    elapsed = asyncio.get_event_loop().time() - _start_time
                    logger.warning(
                        "Claude CLI idle for %ds (no output), killing. "
                        "Total: %.0fs elapsed, %d turns, %d tools",
                        int(idle), elapsed, _turn_count, _tool_count,
                    )
                    proc.kill()
                    await proc.wait()
                    return

        read_task = asyncio.create_task(_read_stream())
        watchdog_task = asyncio.create_task(_idle_watchdog())

        try:
            done, pending = await asyncio.wait(
                {read_task, watchdog_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in pending:
                t.cancel()
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass

            if read_task in done:
                stderr_bytes = read_task.result()
            else:
                # Watchdog killed the process
                logger.warning(
                    "Claude CLI killed by idle watchdog, "
                    "collected %d text chunks",
                    len(text_chunks),
                )
                partial = "\n".join(text_chunks)
                if not partial.strip():
                    raw_output = "\n".join(output_lines)
                    partial = self._extract_text_from_stream_json(raw_output)
                return partial, -1

            # ── Circuit breaker: loop detected → return special code ──
            if _loop_reason:
                partial = "\n".join(text_chunks)
                if not partial.strip():
                    raw_output = "\n".join(output_lines)
                    partial = self._extract_text_from_stream_json(raw_output)
                return (
                    f"LOOP_DETECTED: {_loop_reason}\n{partial[-500:]}"
                ), _LOOP_RC
        except Exception:
            proc.kill()
            await proc.wait()
            partial = "\n".join(text_chunks)
            if not partial.strip():
                raw_output = "\n".join(output_lines)
                partial = self._extract_text_from_stream_json(raw_output)
            return partial, -1

        if proc.returncode != 0:
            stderr_text = stderr_bytes.decode("utf-8", errors="replace")
            logger.warning(
                "Claude CLI returned rc=%d, stderr=%s",
                proc.returncode, stderr_text[:500],
            )

        elapsed = asyncio.get_event_loop().time() - _start_time
        logger.info(
            "Claude CLI completed: rc=%d, %.1fs elapsed, "
            "%d turns, %d tools, %d text chunks, %d output lines",
            proc.returncode, elapsed,
            _turn_count, _tool_count,
            len(text_chunks), len(output_lines),
        )

        full_text = "\n".join(text_chunks)
        if not full_text.strip():
            raw_output = "\n".join(output_lines)
            full_text = self._extract_text_from_stream_json(raw_output)

        return full_text, proc.returncode

    # ------------------------------------------------------------------
    # Scoring
    # ------------------------------------------------------------------

    async def _score_via_tool_call(
        self,
        validation_text: str,
        requirements_block: str,
        req_ids: list[str],
        llm_config: dict,
    ) -> dict[str, Any]:
        """Score acceptance results via OpenAI-compatible function calling.

        Falls back to ``_parse_acceptance_output`` on failure.

        Args:
            validation_text: Free-form text from the Claude Code CLI run.
            requirements_block: Formatted requirements for context.
            req_ids: List of requirement IDs.
            llm_config: LLM config (should be acceptance-specific).

        Returns:
            Acceptance result dict with score, status, checks, etc.
        """
        if not validation_text.strip():
            return {
                "status": "error",
                "score": 0,
                "recommendations": ["No validation output to score"],
            }

        self.sse.on_agent_status(
            self._ACCEPT_NODE, self._ACCEPT_AGENT, "working",
            message="正在汇总 code/api/ux 报告并出最终评分...",
            phase="acceptance_scoring",
            inner_round=self.current_inner_round,
        )

        # ── Tool 1: Overall score (simple, reliable) ──────────
        score_tool = {
            "name": "submit_score",
            "description": "Submit the overall acceptance score.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "score": {
                        "type": "integer",
                        "description": (
                            "Overall score 0-100. "
                            "90-100=passed, 50-89=partial, 0-49=failed."
                        ),
                    },
                    "status": {
                        "type": "string",
                        "enum": ["passed", "partial", "failed"],
                    },
                    "api_score": {
                        "type": "integer",
                        "description": (
                            "API test pass rate 0-100. "
                            "Based on how many API endpoints passed testing."
                        ),
                    },
                    "ux_score": {
                        "type": "integer",
                        "description": "UX/visual quality score 0-100.",
                    },
                    "recommendations": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "fatal_files": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "When score drops sharply due to 1-3 specific "
                            "files (e.g. import error blocking page render, "
                            "build error, runtime crash), list those file "
                            "paths. Leave empty ([]) for normal score drops "
                            "where many files contribute."
                        ),
                    },
                    "ux_failure_reason": {
                        "type": "string",
                        "enum": [
                            "verifier_incomplete",
                            "backend_drift",
                            "frontend_mock",
                            "frontend_fatal",
                            "mixed",
                            "none",
                        ],
                        "description": (
                            "v113: 若 UX phase score < 0.7 的根因分类。"
                            "verifier_incomplete = 验收 agent 没完整做交互/网络检查 (透明承认)；"
                            "backend_drift = API 真实漂移 404/500；"
                            "frontend_mock = 前端用 apiMock 硬编码顶；"
                            "frontend_fatal = 代码白屏/组件崩/import error；"
                            "mixed = 多因素叠加；none = UX 无问题或不适用。"
                            "程序会用 transcript + api_validation 结果交叉验证你的判断，"
                            "冲突时以程序为准。"
                        ),
                    },
                },
                "required": ["score", "status", "ux_score"],
            },
        }

        # ── Tool 2: Per-requirement details (array, not dynamic keys) ─
        # v108 T5: owner enum = {backend, frontend, ui, contract}
        # (fullstack removed — it was a catch-all bucket that
        # absorbed 92.9% of action items in v107.1 and routed them
        # nowhere).  affected_files now required (minItems=1) so
        # downstream owner resolution has file-level data.
        req_tool = {
            "name": "submit_requirements",
            "description": "Submit per-requirement pass/fail details.",
            "input_schema": {
                "type": "object",
                "properties": {
                    "results": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {
                                    # [v117-C2] hard-constrain id to declared main req_ids.
                                    # Sub-ids (e.g. "req-1553.a-sub1" or "req-1553.a.1")
                                    # are NOT allowed. DashScope enforces enum.
                                    "type": "string",
                                    "enum": req_ids,
                                    "description": (
                                        "Main requirement ID (e.g. 'req-1553.a'). "
                                        "Sub-ids (e.g. 'req-1553.a-sub1' or 'req-1553.a.1') "
                                        "are NOT allowed."
                                    ),
                                },
                                "passed": {"type": "boolean"},
                                "reason": {"type": "string"},
                                # v108 T5: owner enum has NO
                                # 'fullstack' escape-hatch.  If the
                                # LLM thinks an item is cross-role,
                                # it must split into multiple
                                # per_requirement entries (one per
                                # role) or use affected_files to
                                # span repos.
                                "owner": {
                                    "type": "string",
                                    "enum": [
                                        "backend", "frontend",
                                        "ui", "contract",
                                    ],
                                    "description": (
                                        "Which role is primarily "
                                        "responsible for fixing "
                                        "this requirement.  Must be "
                                        "a concrete role — "
                                        "cross-role work should be "
                                        "expressed via "
                                        "affected_files spanning "
                                        "multiple repos or by "
                                        "splitting into multiple "
                                        "per_requirement entries."
                                    ),
                                },
                                # v108 T5: required file list so
                                # Roundtable/owner resolution can
                                # route by ownership map instead of
                                # role name alone.
                                "affected_files": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "minItems": 1,
                                    "description": (
                                        "Workspace-relative paths "
                                        "of files affected by this "
                                        "requirement (at least one)."
                                    ),
                                },
                                # v112: Mock 惩罚 — LLM 标记实现是
                                # 桩/Mock，_post_process 会把分数 ×0.5
                                # 打破 best 被 Mock 锁死的天花板。
                                "is_mock_fallback": {
                                    "type": "boolean",
                                    "description": (
                                        "v112: Set true ONLY when "
                                        "the implementation is a "
                                        "stub/mock: returns "
                                        "hardcoded arrays, reads "
                                        "from apiMock.ts / "
                                        "mockData.json, or contains "
                                        "TODO/FIXME pointing to a "
                                        "'real API'. Do NOT mark "
                                        "true just because the data "
                                        "looks simple."
                                    ),
                                },
                                "blocked_by_other_req": {
                                    "type": "string",
                                    "description": (
                                        "v112: When this req's "
                                        "failure is caused by "
                                        "another req's fatal bug "
                                        "(e.g. white screen from "
                                        "broken component blocks "
                                        "all UI verification), set "
                                        "this to the blocking "
                                        "req's id. Empty string "
                                        "when this req's failure "
                                        "is its own fault (not "
                                        "implemented / implemented "
                                        "wrong)."
                                    ),
                                },
                            },
                            "required": [
                                "id", "passed", "reason",
                                "owner", "affected_files",
                            ],
                        },
                    },
                },
                "required": ["results"],
            },
        }

        # Keep legacy tool for backward compat (single-call models)
        tool_def = score_tool

        # Include contracts in scoring context so LLM scores
        # against the agreed specs, not its own assumptions.
        _raw = self._load_contracts_section(max_chars=2000)
        _scoring_contracts = ""
        if _raw:
            _scoring_contracts = (
                "## API Contracts (agreed during planning)\n\n"
                f"{_raw}\n\n"
            )

        scoring_prompt = (
            "You are a QA scoring engine. Based on the validation report "
            "below, call `submit_score` with the overall score.\n\n"
            "**IMPORTANT: ALL text fields MUST be in Chinese (简体中文). "
            "Technical terms can remain in English.**\n\n"
            f"## Requirements\n\n{requirements_block}\n\n"
            + _scoring_contracts
            + f"## Validation Report\n\n{validation_text[-6000:]}\n\n"
            "## Scoring Rules\n\n"
            "- Overall score 90-100 = passed, 50-89 = partial, 0-49 = failed\n"
            "- Runtime errors → overall < 40\n"
            "- Critical build failures → overall < 50\n"
            "- api_score = percentage of API endpoints that passed testing\n"
            "- ux_score weighs 30% of overall\n"
            "- Non-functional features = failure, not 95%\n"
            "- 图片/视觉素材类需求（配图、hero 图、产品图、套图）：以 UX 报告"
            "的内容图真伪结论为准 —— CSS 渐变 / emoji / 内联 SVG / 占位符"
            "充当内容图 = 该需求未完成（fail），不得因页面整体可用而给分\n"
            "- 内容数据身份与用户素材清单不符（交付中出现清单外的虚构条目"
            "替代清单条目）= 对应需求 fail\n\n"
            "## Browser Evidence\n\n"
            "If report includes screenshots/page content → score UX normally.\n"
            "If ONLY code review + curl → ux_score 10-30.\n"
            "If API test report shows endpoint results → set api_score "
            "based on pass rate.\n"
            "\n## fatal_files 判定（v111）\n"
            "如果分数下降的根因是 1-3 个具体文件的级联错误（导致白屏 / "
            "import 失败 / build 中断 / 多个 requirement 同时失效），列出这些"
            "文件路径到 fatal_files。否则留空 []。\n"
            "不要列\"功能未实现\"类的文件 —— 那是要补的内容，"
            "不是 fatal。\n"
            "\n## Mock 识别（v112）\n"
            "以下情况必须将 is_mock_fallback=true：\n"
            "- 接口返回硬编码数组/对象（`return [{id:1,...}, {id:2,...}]`）\n"
            "- 数据来自 apiMock.ts / mockData.{ts,js,json} / `__mocks__/`\n"
            "- 代码含 TODO / FIXME 指向 'real API' / 'backend endpoint'\n"
            "- 前端 Vite mock middleware（vite.config 的 mockApi 插件）\n"
            "- 后端 route handler 内写死的 `res.json([...])` 常量\n"
            "不要仅因数据结构简单就标 true —— 真实业务数据也可能简单。\n"
            "\n## UX 根因分类（v113）\n"
            "若 UX phase 分数 < 0.7，必须在 `ux_failure_reason` 字段分类：\n"
            "- verifier_incomplete: 我（验收 agent）没做完整的 browser_click / "
            "browser_network_requests / browser_fill_form（≥5/≥3/≥3）。透明承认即可，\n"
            "  orchestrator 会触发 re-run 而非扣分。\n"
            "- backend_drift: API 真实漂移（404/500 率 > 30%），前端代码没问题\n"
            "- frontend_mock: 前端用 apiMock.ts / mockData 硬编码数据顶，没真连 API\n"
            "- frontend_fatal: 代码白屏 / 组件 throw / import error / build failure\n"
            "- mixed: 多因素叠加\n"
            "- none: UX 分数 >= 0.7 或不适用\n"
            "程序会用 transcript (browser_click/network/fill 计数) 和 "
            "api_validation 结果交叉验证，冲突时以程序为准。\n"
            "\n## 阻塞识别（v112）\n"
            "若某 req fail 是因为另一个 req 的致命 bug（页面白屏、接口全 500 等）\n"
            "阻塞验证路径，将 blocked_by_other_req 设为源头 req 的 id。这样分数\n"
            "会降半而非归零，避免 1 个致命 bug 放大成 N 个 0%。\n"
            "仅当确实是自身未实现 / 实现错时留空。\n"
            "注意：blocker 必须是 fatal bug 源头（自身 blocked_by_other_req 留空），\n"
            "不能链式引用（A→B→C），否则不生效。\n"
        )

        # v109 E: inject PreCheck hints so scoring LLM sees drift /
        # api_unreachable signals that PreCheck captured but didn't
        # block on.  Empty stashes leave prompt unchanged.
        # v110: also inject env_issues (port_unreachable /
        # port_drifted / health_unreachable) that previously caused
        # env_failed early-exit.  Now LLM sees them as hints and can
        # emit targeted action_items.
        _v109_drift = getattr(
            self, "_pending_precheck_drift", [],
        ) or []
        _v109_api_errs = getattr(
            self, "_pending_precheck_api_errors", [],
        ) or []
        _v110_env_issues = getattr(
            self, "_pending_precheck_env_issues", [],
        ) or []
        scoring_prompt += _format_precheck_hints(
            _v109_drift, _v109_api_errs, env_issues=_v110_env_issues,
        )

        try:
            import anthropic

            accept_cfg = self.config.get("acceptance_llm_config") or llm_config
            base_url = accept_cfg.get("anthropic_base_url", "")
            api_key = accept_cfg.get("anthropic_api_key", "")
            model = (
                accept_cfg.get("scoring_model")
                or accept_cfg.get("model", "")
            )

            if not base_url or not api_key or not model:
                logger.warning(
                    "Acceptance LLM config incomplete, falling back to parse"
                )
                return self._parse_acceptance_output(validation_text)

            _retry_count = 0
            client = anthropic.AsyncAnthropic(
                base_url=base_url, api_key=api_key,
            )

            # Scoring is a structured extraction task — thinking adds
            # latency without benefit.  Disabling thinking also unlocks
            # tool_choice=tool on DashScope (qwen), which guarantees the
            # model calls submit_score instead of responding
            # with plain text.  Tested: all providers work with
            # thinking=disabled + tool_choice=tool.
            create_kwargs = dict(
                model=model,
                max_tokens=4096,
                messages=[
                    {"role": "user", "content": scoring_prompt},
                ],
                tools=[tool_def],
                tool_choice={
                    "type": "tool",
                    "name": "submit_score",
                },
                thinking={"type": "disabled"},
            )

            # TODO(v105 P1.5): consider wrapping with
            # _iter_with_chunk_idle_guard if adopting streaming for
            # incremental score chunks.
            response = await asyncio.wait_for(
                client.messages.create(**create_kwargs),
                timeout=60,
            )

            # v105 P2.9: merge all submit_score tool_use blocks
            # (LLM sometimes emits multiple; later-wins).
            tool_input = _merge_tool_use_blocks(
                response.content, "submit_score",
            )

            if not tool_input:
                text_content = " ".join(
                    b.text for b in response.content if b.type == "text"
                )
                logger.warning(
                    "No tool_use in response, falling back to parse. "
                    "content=%s",
                    text_content[:500],
                )
                return self._parse_acceptance_output(validation_text)

            # Unwrap DashScope raw_arguments if needed
            from orchestration.container_orchestrator import _unwrap_tool_input
            tool_input = _unwrap_tool_input(tool_input)

            data = tool_input if isinstance(tool_input, dict) else json.loads(tool_input)

            # Detect unwrap failure: data still has raw_arguments but no score
            if "raw_arguments" in data and "score" not in data:
                import re as _re
                raw_str = str(data["raw_arguments"])
                score_match = _re.search(r'"score"\s*:\s*(\d+)', raw_str)
                if score_match:
                    logger.warning(
                        "raw_arguments unwrap failed, extracting score "
                        "via regex: %s", score_match.group(1),
                    )
                    return self._parse_acceptance_output(raw_str)

            # Normalise score to 0.0-1.0
            score = data.get("score", 0)
            if isinstance(score, (int, float)) and score > 1:
                score = score / 100.0
            data["score"] = score

            # Map ux_score to user_experience for downstream compat
            if "ux_score" in data and "user_experience" not in data:
                data["user_experience"] = {
                    "score": data.pop("ux_score"),
                }

            logger.info(
                "Acceptance scored via tool_use: round=%s score=%s status=%s",
                self.config.get("_current_round", 1),
                data.get("score"), data.get("status"),
            )

            # ── Call 2: per-requirement details (separate, simpler) ──
            # Uses an array schema (not dynamic keys) which LLMs
            # handle much more reliably.
            # A3: gap between call 1 and 2 to avoid per-second rate
            # cap; also dedicated backoff since DashScope throttles
            # the 2nd call most often.
            await asyncio.sleep(0.3)
            try:
                # v117-D: batch per-requirement scoring into chunks of 20
                # to avoid 60s timeout on 79-req JSON emission.
                # Root cause: DashScope qwen3.5-plus needs >60s for 79-req
                # submit_requirements JSON; old single call always timed out.
                CHUNK_SIZE = 20
                req_chunks = _chunk_ids(req_ids, CHUNK_SIZE)
                logger.info(
                    "[v117-D] Per-req scoring: %d reqs → %d chunk(s) of %d",
                    len(req_ids), len(req_chunks), CHUNK_SIZE,
                )

                # Pre-compute shared prompt fragments (same for every chunk)
                _v109_drift2 = getattr(
                    self, "_pending_precheck_drift", [],
                ) or []
                _v109_api_errs2 = getattr(
                    self, "_pending_precheck_api_errors", [],
                ) or []
                _v110_env_issues2 = getattr(
                    self, "_pending_precheck_env_issues", [],
                ) or []
                _precheck_hints = _format_precheck_hints(
                    _v109_drift2, _v109_api_errs2,
                    env_issues=_v110_env_issues2,
                )

                # v165: file inventory — give acceptance LLM the real
                # project file paths so `affected_files` references real
                # files instead of guessing extensions.
                # Root cause (project 748 R3, 9/95 plan-critique force_pass):
                # acceptance LLM wrote affected_files=["...adminController.js"]
                # but project is TypeScript (adminController.ts). Fix-round
                # subtask locked the .js path; planner couldn't satisfy the
                # lock without lying → 5-iter loop → force_pass with
                # unresolved CE → fix-round agent wrote broken code →
                # 15 reqs regressed → R3 was reverted.
                _file_inventory_block = ""
                try:
                    _delivery_dir = (
                        getattr(self.workspace, "repo_dir", None)
                        or "/workspace/delivery"
                    )
                    if os.path.isdir(_delivery_dir):
                        import subprocess
                        _find_result = subprocess.run(
                            [
                                "find", _delivery_dir, "-type", "f",
                                "(",
                                "-name", "*.ts", "-o", "-name", "*.tsx",
                                "-o", "-name", "*.js", "-o", "-name", "*.jsx",
                                "-o", "-name", "*.py", "-o", "-name", "*.go",
                                "-o", "-name", "*.java", "-o", "-name", "*.rs",
                                "-o", "-name", "*.vue", "-o", "-name", "*.svelte",
                                "-o", "-name", "*.html", "-o", "-name", "*.css",
                                "-o", "-name", "*.scss", "-o", "-name", "*.json",
                                "-o", "-name", "*.md",
                                ")",
                                "-not", "-path", "*/node_modules/*",
                                "-not", "-path", "*/.git/*",
                                "-not", "-path", "*/dist/*",
                                "-not", "-path", "*/build/*",
                                "-not", "-path", "*/.next/*",
                                "-not", "-path", "*/target/*",
                                "-not", "-path", "*/__pycache__/*",
                            ],
                            capture_output=True, text=True, timeout=15,
                        )
                        if _find_result.returncode == 0:
                            _prefix = _delivery_dir.rstrip("/") + "/"
                            _files = [
                                (ln[len(_prefix):] if ln.startswith(_prefix) else ln)
                                for ln in _find_result.stdout.splitlines()
                                if ln.strip()
                            ]
                            if _files:
                                from collections import Counter as _C
                                _exts = _C(
                                    os.path.splitext(f)[1] or "(noext)"
                                    for f in _files
                                )
                                _ext_summary = ", ".join(
                                    f"{e}:{n}"
                                    for e, n in _exts.most_common(8)
                                )
                                _capped = _files[:300]
                                _overflow = (
                                    f"\n... ({len(_files) - 300} more files)"
                                    if len(_files) > 300 else ""
                                )
                                _file_inventory_block = (
                                    "\n## 项目实际文件清单 (v165)\n"
                                    f"扩展名分布: {_ext_summary}\n"
                                    "文件 (workspace-relative):\n"
                                    + "\n".join(f"- {f}" for f in _capped)
                                    + _overflow
                                    + "\n\n"
                                    "**affected_files 字段必须从上面这份清单选**: "
                                    "不要凭经验猜后缀名 (如本项目是 .ts 就别"
                                    "写 .js 路径)。如果一个 req 需要新建文件,"
                                    "用 `<dir>/<filename.<ext>>` 格式且 ext "
                                    "要和项目主流后缀一致 (看上面分布)。\n"
                                )
                                logger.info(
                                    "[v165] acceptance file inventory injected: "
                                    "%d files, ext=%s",
                                    len(_files), _ext_summary,
                                )
                except Exception as _inv_exc:
                    logger.warning(
                        "[v165] file inventory build failed: %s — "
                        "acceptance prompt will lack inventory",
                        _inv_exc,
                    )

                _max_retries = 5
                _base_delay = 5
                req_data: dict | None = None
                results: list = []
                missing_ids: list[str] = []
                # Track last chunk_response for diagnostic dump below
                req_response = None

                # P4: confirmation-flow guardrail — parsed once, same
                # block for every chunk (like _precheck_hints).
                _conf_req_texts = dict(re.findall(
                    r"### Requirement \[([^\]]+)\]\n"
                    r"(.*?)(?=\n### Requirement \[|\Z)",
                    requirements_block or "", re.S,
                ))
                _confirmation_block = self._format_confirmation_flow_block(
                    _conf_req_texts,
                )

                for chunk_idx, chunk in enumerate(req_chunks):
                    chunk_req_list = ", ".join(chunk)
                    chunk_prompt = (
                        f"Based on the same validation report, call "
                        f"`submit_requirements` with pass/fail for EACH "
                        f"of these {len(chunk)} requirements "
                        f"(chunk {chunk_idx + 1}/{len(req_chunks)}): "
                        f"{chunk_req_list}\n\n"
                        f"## Requirements\n\n{requirements_block}\n\n"
                        f"## Validation Report (excerpt)\n\n"
                        f"{validation_text[-4000:]}\n\n"
                        "## Required fields (v108)\n"
                        "For EACH failing requirement you must supply:\n"
                        "- `owner`: one of {backend, frontend, ui, "
                        "contract}.  NOT 'fullstack'.  Pick the role "
                        "that owns the fix; if the fix spans roles, "
                        "split the requirement or list files from "
                        "multiple repos in affected_files.\n"
                        "- `affected_files`: at least one "
                        "workspace-relative file path that the fix will "
                        "touch.  No empty arrays.\n"
                    )
                    # P1: document deliveries need a crisp pass rule —
                    # per-req score is binary (100 if passed else 0),
                    # so an ambiguous "has issues" report must not
                    # coin-flip the verdict.
                    if (self.config.get("artifact_type") or "") == "document":
                        chunk_prompt += (
                            "\n## 文档类交付判定规则（P1）\n"
                            "本项目为文档类交付（document）。对每条需求：\n"
                            "- passed=true 当且仅当：报告中该需求结论为"
                            "'通过'，或覆盖率 ≥80% 且不存在'内容模块缺失"
                            "/关键数字被证实错误'\n"
                            "- 数据来源未标注、缺引用日期、格式与措辞建议等"
                            "改进项 **不构成 failed**\n"
                            "- 严禁仅因报告含问题清单就判 failed —— 只有"
                            "模块缺失或数字错误才是 failed\n"
                            "- failing 需求的 owner 统一填 'contract'，"
                            "affected_files 填对应文档路径\n"
                        )
                    # v115-3c: CRITICAL directive forbidding sub-id format
                    # (per-chunk: only reference this chunk's ids)
                    chunk_prompt += (
                        "\n## CRITICAL: id 字段规则（v115-3c）\n"
                        f"每个 results item 的 `id` 字段必须从以下列表精确匹配:\n"
                        f"{', '.join(chunk)}\n\n"
                        "**禁止使用 sub-id 格式** (如 'req-1569.a', 'req-1569.c', "
                        "'req-1553.p1')。即使原始 req 有 checkpoint 子任务拆分，"
                        "也要用 MAIN id 汇总。如果某主 req 的 sub 有 pass 有 "
                        "fail，用 overall passed=false + reason 描述 sub 状态。\n"
                    )
                    # v109/v110: PreCheck hints same for every chunk
                    chunk_prompt += _precheck_hints
                    # P4: mechanical action-evidence verdicts (same for
                    # every chunk; empty string when none registered)
                    chunk_prompt += self._format_execution_evidence_block()
                    # P4: confirmation-flow guardrail (same every chunk)
                    chunk_prompt += _confirmation_block
                    # v165: file inventory (same for every chunk)
                    if _file_inventory_block:
                        chunk_prompt += _file_inventory_block

                    chunk_response = None
                    for _attempt in range(_max_retries):
                        try:
                            chunk_response = await asyncio.wait_for(
                                client.messages.create(
                                    model=model,
                                    max_tokens=8192,
                                    messages=[
                                        {"role": "user",
                                         "content": chunk_prompt},
                                    ],
                                    tools=[req_tool],
                                    tool_choice={
                                        "type": "tool",
                                        "name": "submit_requirements",
                                    },
                                    thinking={"type": "disabled"},
                                ),
                                # v117-D-A: raised 60s → 300s for 20-req
                                # chunk safety margin
                                timeout=300,
                            )
                            break
                        except Exception as _e:
                            # v117-D-C: explicit TimeoutError branch —
                            # str(TimeoutError())=="" so old throttle
                            # detection silently fell through to raise.
                            if isinstance(
                                _e, (asyncio.TimeoutError, TimeoutError),
                            ):
                                if _attempt < _max_retries - 1:
                                    _delay = _base_delay * (2 ** _attempt)
                                    logger.warning(
                                        "[v117-D] Per-req chunk %d/%d "
                                        "timeout (retry %d/%d after %ss)",
                                        chunk_idx + 1, len(req_chunks),
                                        _attempt + 1, _max_retries,
                                        _delay,
                                    )
                                    await asyncio.sleep(_delay)
                                    continue
                                logger.warning(
                                    "[v117-D] Per-req chunk %d/%d timeout "
                                    "exhausted retries — skipping chunk",
                                    chunk_idx + 1, len(req_chunks),
                                )
                                break  # skip this chunk
                            _lower = str(_e).lower()
                            is_throttle = any(
                                k in _lower for k in (
                                    "429", "rate limit", "throttl",
                                    "503", "502",
                                )
                            )
                            if (
                                is_throttle
                                and _attempt < _max_retries - 1
                            ):
                                _delay = _base_delay * (2 ** _attempt)
                                logger.warning(
                                    "[v117-D] Per-req chunk %d/%d throttle "
                                    "(retry %d/%d after %ss): %s",
                                    chunk_idx + 1, len(req_chunks),
                                    _attempt + 1, _max_retries,
                                    _delay, str(_e)[:120],
                                )
                                await asyncio.sleep(_delay)
                                continue
                            raise

                    if chunk_response is None:
                        logger.warning(
                            "[v117-D] Chunk %d/%d exhausted retries — skipping",
                            chunk_idx + 1, len(req_chunks),
                        )
                        continue

                    # Keep last chunk_response for diagnostic dump
                    req_response = chunk_response

                    # v105 P2.9: merge all submit_requirements tool_use blocks
                    chunk_data = _merge_tool_use_blocks(
                        chunk_response.content, "submit_requirements",
                    )
                    if chunk_data:
                        chunk_data = _unwrap_tool_input(chunk_data)
                    if isinstance(chunk_data, dict):
                        chunk_results = chunk_data.get("results", []) or []
                        # v164: type guard — DashScope qwen3.5-plus has been
                        # observed to occasionally return results as a JSON
                        # string instead of a list (e.g. results="[{...}]").
                        # Without this guard `list.extend(str)` iterates the
                        # string character-by-character, producing thousands
                        # of single-char "results" that all fail the v117-C1
                        # dict check and silently drop the entire chunk
                        # (observed: project 748 R1 chunk 4 → 2551 chars
                        # instead of 11 reqs; project 729 R1 chunk 2 → 2412
                        # chars instead of 13 reqs).
                        if not isinstance(chunk_results, list):
                            self._v164_dump_bad_chunk(
                                chunk_idx=chunk_idx,
                                chunk_total=len(req_chunks),
                                chunk_req_ids=chunk,
                                chunk_data=chunk_data,
                                chunk_response=chunk_response,
                            )
                            # Try one-shot recovery: if it's a string,
                            # attempt to json.loads it as a list.  When the
                            # string is a max_tokens-truncated array (round
                            # 270b004d chunk 1: 20 reqs zeroed, req_avg
                            # crushed 65%→32%), json.loads fails wholesale —
                            # salvage the complete leading objects instead
                            # of dropping the entire chunk.
                            if isinstance(chunk_results, str):
                                try:
                                    parsed = json.loads(chunk_results)
                                except (json.JSONDecodeError, ValueError):
                                    parsed = _salvage_json_list(chunk_results)
                                    if parsed:
                                        logger.warning(
                                            "[v164] Chunk %d/%d salvaged %d "
                                            "complete item(s) from truncated "
                                            "JSON string",
                                            chunk_idx + 1, len(req_chunks),
                                            len(parsed),
                                        )
                                if isinstance(parsed, list):
                                    chunk_results = parsed
                                    if parsed:
                                        logger.info(
                                            "[v164] Chunk %d/%d recovered "
                                            "results via str parse "
                                            "→ %d items",
                                            chunk_idx + 1, len(req_chunks),
                                            len(parsed),
                                        )
                                else:
                                    chunk_results = []
                            else:
                                chunk_results = []
                        results.extend(chunk_results)
                        logger.info(
                            "[v117-D] Chunk %d/%d scored %d req(s)",
                            chunk_idx + 1, len(req_chunks),
                            len(chunk_results),
                        )
                    # Small gap between chunks to avoid per-second rate cap
                    if chunk_idx < len(req_chunks) - 1:
                        await asyncio.sleep(0.3)

                # Field-completeness check on the MERGED results (once,
                # after all chunks). No field-retry loop in v117-D —
                # per_req_empty_cap threshold handles partial data.
                # TODO(v118): retry only missing-id chunks if missing_ids > 0.
                req_data = {"results": results}
                missing_ids = _missing_required_req_fields(
                    results,
                    req_ids=req_ids,  # v115-3a
                )
                _results_empty = not results
                if missing_ids or _results_empty:
                    logger.warning(
                        "[v117-D] Per-req aggregate after all chunks: "
                        "missing_ids=%d, empty=%s — accepting partial "
                        "(v118 will retry missing chunks)",
                        len(missing_ids), _results_empty,
                    )
                else:
                    logger.info(
                        "[v117-D] Per-req aggregate: %d results, "
                        "missing_ids=0, empty=False",
                        len(results),
                    )

                # v114-1 Layer A (v115-3b extended): diagnostic log if
                # results still empty or all ids are sub-ids after all retries
                # (LLM didn't call submit_requirements, returned empty dict,
                # or returned sub-id format like req-1569.a). Dumps raw
                # response preview for future root-cause analysis.
                # v115-3b: broaden trigger — not results OR all item.id not
                # in (req_ids or []) (catches sub-id mismatch from v112).
                # v124: guard against non-dict items in results (LLM
                # occasionally returns malformed entries mixed with dicts).
                # Previously _i.get() crashed with AttributeError on str.
                _no_valid_results = (
                    not results
                    or all(
                        not (
                            isinstance(_i, dict)
                            and isinstance(_i.get("id"), str)
                            and _i.get("id") in (req_ids or [])
                        )
                        for _i in (results or [])
                    )
                )
                if _no_valid_results:
                    try:
                        _raw_preview = ""
                        if req_response is not None:
                            for _blk in getattr(req_response, "content", []) or []:
                                _raw_preview += str(_blk)[:800]
                        logger.warning(
                            "[v114-1A] per_requirement_empty_dump: "
                            "retries=%d req_ids=%d raw_response_preview=%s",
                            _MAX_REQ_FIELD_RETRIES + 1,
                            len(req_ids) if req_ids is not None else -1,
                            _raw_preview[:1500],
                        )
                    except Exception as _dump_e:
                        logger.warning(
                            "[v114-1A] diagnostic dump failed: %s", _dump_e,
                        )
                    # v114-1C: fallback synthesize when retries exhausted
                    try:
                        _fallback_per_req = _synthesize_per_req_fallback(
                            acceptance=data,
                            requirements=[
                                {"id": _rid} for _rid in req_ids
                            ],
                        )
                        if _fallback_per_req:
                            data["per_requirement"] = _fallback_per_req
                            data["per_requirement_synthesized"] = True
                            logger.warning(
                                "[v114-1C] synthesized per_requirement for "
                                "%d req(s) from overall score + fatal_files",
                                len(_fallback_per_req),
                            )
                    except Exception as _syn_e:
                        logger.warning(
                            "[v114-1C] fallback synthesize failed: %s",
                            _syn_e,
                        )

                # v117-C1: synthesize guard + sub-id whitelist filter
                if results and not data.get("per_requirement_synthesized"):
                    req_ids_set = set(req_ids)
                    filtered = []
                    dropped = []
                    for item in results:
                        if not isinstance(item, dict):
                            dropped.append(repr(item)[:40])
                            continue
                        rid = item.get("id", "") or ""
                        canonical = _canonicalize_req_id(rid, req_ids_set)
                        if canonical is None:
                            dropped.append(rid)
                            continue
                        if canonical != rid:
                            item["id"] = canonical
                        filtered.append(item)
                    if dropped:
                        logger.warning(
                            "[v117-C1] Dropped %d invalid req_ids: %s",
                            len(dropped), dropped[:5],
                        )
                    results = filtered
                    # Convert array to dict for downstream.
                    # v108 T5: preserve owner + affected_files so
                    # Roundtable can route with them (T6).
                    per_req = {}
                    for item in results:
                        rid = item.get("id", "")
                        if not rid:
                            continue
                        entry = {
                            "score": (
                                100 if item.get("passed") else 0
                            ),
                            "passed": item.get("passed"),
                            "reason": item.get("reason", ""),
                        }
                        owner_val = item.get("owner")
                        if isinstance(owner_val, str) and owner_val:
                            entry["owner"] = owner_val
                        af_val = item.get("affected_files")
                        if isinstance(af_val, list) and af_val:
                            entry["affected_files"] = [
                                f for f in af_val
                                if isinstance(f, str) and f
                            ]
                        per_req[rid] = entry
                    data["per_requirement"] = per_req
                    logger.info(
                        "Per-requirement scored: %d/%d reqs "
                        "(missing_fields=%d)",
                        len(per_req), len(req_ids),
                        len(missing_ids),
                    )
                elif data.get("per_requirement_synthesized"):
                    logger.info(
                        "[v117-C1] Skip per_req rebuild: "
                        "synthesize already filled per_requirement"
                    )
            except Exception as req_exc:
                logger.warning(
                    "[v117-C3] Per-requirement scoring failed (%s: %r), "
                    "continuing with overall score only",
                    type(req_exc).__name__,
                    req_exc,
                )

            return data

        except Exception as exc:
            logger.warning(
                "Tool-call scoring failed (%s), falling back to parse",
                exc,
            )
            return self._parse_acceptance_output(validation_text)
        finally:
            # v109 E: clear PreCheck stashes whether acceptance
            # succeeded or fell back — PreCheck re-populates from
            # scratch next round (container_orchestrator.py:15028/
            # 15103 reset to []), but we clear here defensively so
            # the acceptance method's contract is "after I return,
            # stashes are empty".
            # v110: same for env_issues stash.
            self._pending_precheck_drift = []
            self._pending_precheck_api_errors = []
            self._pending_precheck_env_issues = []

    @staticmethod
    def _parse_acceptance_output(output: str) -> dict[str, Any]:
        """Extract JSON acceptance result from Claude Code output."""
        # Strip <think>...</think> blocks (reasoning models like MiniMax)
        output = re.sub(r"<think>.*?</think>", "", output, flags=re.DOTALL).strip()

        # Try to find JSON block
        json_match = re.search(
            r"```(?:json)?\s*\n(.*?)\n```", output, re.DOTALL
        )
        if json_match:
            try:
                data = json.loads(json_match.group(1))
                score = data.get("score", 0)
                if isinstance(score, (int, float)) and score > 1:
                    score = score / 100.0
                data["score"] = score
                return data
            except json.JSONDecodeError:
                pass

        # Fallback: try parsing entire output as JSON
        try:
            data = json.loads(output.strip())
            score = data.get("score", 0)
            if isinstance(score, (int, float)) and score > 1:
                score = score / 100.0
            data["score"] = score
            return data
        except (json.JSONDecodeError, ValueError):
            pass

        # Fallback: try to find any JSON object in output
        json_obj_match = re.search(
            r'\{\s*"score"\s*:', output, re.DOTALL
        )
        if json_obj_match:
            start = json_obj_match.start()
            depth = 0
            for i in range(start, len(output)):
                if output[i] == '{':
                    depth += 1
                elif output[i] == '}':
                    depth -= 1
                    if depth == 0:
                        try:
                            data = json.loads(output[start:i + 1])
                            score = data.get("score", 0)
                            if isinstance(score, (int, float)) and score > 1:
                                score = score / 100.0
                            data["score"] = score
                            return data
                        except json.JSONDecodeError:
                            break

        # Fallback: extract score from natural language
        # Match English ("score: 67") and Chinese ("总体评分: 67/100",
        # "总分: 67") formats commonly found in validation reports.
        score_match = re.search(
            r'(?:overall\s+)?(?:score|总体?评分|总分)[:\s*]+(\d+)',
            output, re.IGNORECASE,
        )
        if score_match:
            raw_score = int(score_match.group(1))
            score = raw_score / 100.0 if raw_score > 1 else raw_score
            status = (
                "passed" if score >= 0.9
                else "partial" if score >= 0.5
                else "failed"
            )
            logger.info(
                "Acceptance: extracted score %s from text fallback",
                score,
            )
            return {
                "status": status,
                "score": score,
                "recommendations": [],
                "raw_output": output[:2000],
            }

        # Could not parse
        return {
            "status": "error",
            "score": 0.0,
            "recommendations": [
                "Could not parse acceptance output",
                output[:500],
            ],
            "raw_output": output[:2000],
        }

    # ------------------------------------------------------------------
    # Context building
    # ------------------------------------------------------------------

    def _load_execution_evidence(self) -> list[dict]:
        """Load agent-registered action evidence (P4 execution nodes).

        Agents performing world-state actions (publish, deploy, modify
        live content) must register them in
        ``shared/execution_evidence.json`` with a mechanically
        verifiable ``verify`` clause (see ``_TASK_RULES_RECAP`` in
        container_orchestrator). Shape-defensive: anything malformed
        yields an empty list.

        Returns:
            `list[dict]`:
                The ``actions`` entries that are dicts with a non-empty
                ``req_id``.
        """
        if not getattr(self, "_shared_dir", None):
            return []
        path = os.path.join(self._shared_dir, "execution_evidence.json")
        if not os.path.exists(path):
            return []
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            actions = data.get("actions") if isinstance(data, dict) else None
            return [
                a for a in (actions or [])
                if isinstance(a, dict) and a.get("req_id")
            ]
        except Exception:
            logger.warning("[exec-evidence] unreadable evidence file %s",
                           path, exc_info=True)
            return []

    def _verify_execution_evidence(self) -> dict:
        """Mechanically verify each registered action (P4, binary).

        ``verify.type == "http"``: curl the URL (15s cap); pass iff the
        request succeeds AND, when ``expect_contains`` is set, the body
        contains it (``expect_status`` overrides the 2xx default).
        ``verify.type == "command"``: run the command with a 20s cap;
        pass iff exit code 0. Anything else — including a missing or
        empty ``verify`` — fails: unverifiable claims are not evidence.

        Returns:
            `dict`:
                ``{req_id: [{"action", "passed", "detail"}, ...]}``.
        """
        import subprocess

        report: dict[str, list[dict]] = {}
        for entry in self._load_execution_evidence():
            req_id = str(entry.get("req_id"))
            action = str(entry.get("action", ""))[:300]
            verify = entry.get("verify") or {}
            vtype = (verify.get("type") or "").lower()
            passed, detail = False, "no verify clause"
            try:
                if vtype == "http" and verify.get("url"):
                    url = str(verify["url"])
                    proc = subprocess.run(
                        ["curl", "-s", "-o", "-", "-w",
                         "\n%{http_code}", "--max-time", "15", url],
                        capture_output=True, text=True, timeout=25,
                    )
                    body, _, code = proc.stdout.rpartition("\n")
                    expect_status = str(
                        verify.get("expect_status", "")) or None
                    status_ok = (
                        code == expect_status if expect_status
                        else code.startswith("2")
                    )
                    contains = verify.get("expect_contains")
                    contains_ok = (
                        str(contains) in body if contains else True
                    )
                    passed = bool(status_ok and contains_ok)
                    detail = (
                        f"GET {url} -> {code}"
                        + ("" if contains_ok else
                           f"; body missing {contains!r}")
                    )
                elif vtype == "command" and verify.get("cmd"):
                    cmd = str(verify["cmd"])
                    proc = subprocess.run(
                        cmd, shell=True, capture_output=True, text=True,
                        timeout=20,
                        cwd=os.path.dirname(self._shared_dir)
                        if getattr(self, "_shared_dir", None) else None,
                    )
                    passed = proc.returncode == 0
                    tail = (proc.stdout or proc.stderr or "")[-200:]
                    detail = f"$ {cmd} -> exit {proc.returncode}; {tail}"
            except Exception as exc:
                passed, detail = False, f"verify error: {exc}"
            report.setdefault(req_id, []).append({
                "action": action, "passed": passed, "detail": detail,
            })
        self._execution_evidence_report = report
        if report:
            logger.info("[exec-evidence] verified %d actions across %d "
                        "reqs", sum(len(v) for v in report.values()),
                        len(report))
        return report

    _CONFIRMATION_REQ_RE = re.compile(
        r"request_confirmation|向我确认|向用户确认|需.{0,3}(?:我|用户).{0,3}确认"
        r"|经(?:我|用户).{0,3}(?:确认|同意)|征得.{0,6}同意|确认后(?:再|才)"
        r"|获得.{0,4}确认|(?:我|用户)确认后",
    )

    def _load_user_gate_log(self) -> list[dict]:
        """Load the round's user-gate audit log (confirmation flow).

        Written by the orchestrator's gate scan loop / reply handler
        (``_append_user_gate_log``). Empty list when the round never
        raised a confirmation.
        """
        if not getattr(self, "_shared_dir", None):
            return []
        path = os.path.join(self._shared_dir, "user_gate_log.json")
        if not os.path.exists(path):
            return []
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            return [e for e in data if isinstance(e, dict)] \
                if isinstance(data, list) else []
        except Exception:
            return []

    def _format_confirmation_flow_block(self, req_texts: dict) -> str:
        """Enforce confirmation-flow requirements in the chunk critic.

        Mechanically detects requirements whose text demands user
        confirmation (regex, deterministic) and cross-checks the gate
        audit log. A confirmation-demanding requirement with NO gate
        record must fail — this is the guardrail for the skipped-
        confirmation e2e finding (project 800: 公告未经确认直接上线).

        Args:
            req_texts (`dict`):
                Mapping of requirement id -> description text.

        Returns:
            `str`:
                Prompt block, or empty string when no requirement
                demands confirmation.
        """
        flagged = [
            rid for rid, text in req_texts.items()
            if self._CONFIRMATION_REQ_RE.search(text or "")
        ]
        if not flagged:
            self._confirmation_unmet = []
            return ""
        gate_log = self._load_user_gate_log()
        requested = [e for e in gate_log if e.get("event") == "requested"]
        replied = [e for e in gate_log if e.get("event") == "replied"]
        # A confirmation is evidence only when one request and one positive
        # reply carry the same round/request/question identity.  Older logs
        # without the identity fields are intentionally not accepted: a
        # naked `replied` record cannot prove this round was approved.
        active_round_id = str(getattr(self, "execution_round_id", ""))
        requested_keys = {
            (
                str(entry.get("execution_round_id", "")),
                str(entry.get("request_id", "")),
                str(entry.get("question_digest", "")),
            )
            for entry in requested
            if entry.get("execution_round_id")
            and entry.get("request_id")
            and entry.get("question_digest")
        }
        matching_yes = [
            entry for entry in replied
            if str(entry.get("answer", "")).strip().lower() == "yes"
            and (
                str(entry.get("execution_round_id", "")),
                str(entry.get("request_id", "")),
                str(entry.get("question_digest", "")),
            ) in requested_keys
            and (
                not active_round_id
                or str(entry.get("execution_round_id", "")) == active_round_id
            )
        ]
        # Deterministic circuit-breaker set: confirmation-demanding reqs
        # with no user reply on record. Consumed by the final verdict —
        # these can NOT be averaged away by an otherwise-high score
        # (round 800-2: 98% overall shipped an unconfirmed publish).
        self._confirmation_unmet = [] if matching_yes else list(flagged)
        lines = [
            "\n## 用户确认流程核查（机械检测，确定性事实）\n",
            f"以下需求的文本明确要求【先经用户确认再实施】：{', '.join(flagged)}\n",
        ]
        if matching_yes:
            lines.append(
                f"本轮确认记录：发起 {len(requested)} 次，用户回复 "
                f"{len(matching_yes)} 次——"
            )
            for e in matching_yes[:5]:
                lines.append(
                    f"  - {e.get('request_id')}: 用户回复 "
                    f"{e.get('answer')!r}"
                )
            lines.append(
                "判定规则：上述需求若其内容对应的确认已获用户肯定回复，"
                "按内容质量正常判定；确认被用户拒绝(no)却仍实施的，判 "
                "passed=false。\n"
            )
        else:
            lines.append(
                "本轮用户确认记录：**无**（user_gate_log 为空——agent 从未"
                "调用 request_confirmation）。\n"
                "判定规则（强制）：上述需求判 passed=false，reason 必须写明"
                "'需求要求先经用户确认，但本轮未发生任何用户确认流程；请在"
                "修复轮使用 request_confirmation 工具向用户确认后再实施'，"
                "owner 填 'contract'。即使内容本身已实现也不得判 passed。\n"
            )
        return "\n".join(lines)

    def _format_execution_evidence_block(self) -> str:
        """Render the evidence verdicts as a chunk-critic prompt block.

        Empty string when no evidence was registered — the critic then
        judges purely from the validation report, unchanged behavior.
        """
        report = getattr(self, "_execution_evidence_report", None) or {}
        if not report:
            return ""
        lines = [
            "\n## 动作类需求机械验证结果（P4 execution evidence）\n",
            "以下需求登记了世界状态动作，验收器已**机械执行**其 verify "
            "断言，结果如下（这是确定性事实，优先级高于报告推测）：\n",
        ]
        for req_id, actions in report.items():
            all_ok = all(a["passed"] for a in actions)
            lines.append(
                f"- {req_id}: {'✅ 全部动作验证通过' if all_ok else '❌ 存在验证失败的动作'}"
            )
            for a in actions:
                mark = "✓" if a["passed"] else "✗"
                lines.append(f"  - {mark} {a['action']} — {a['detail']}")
        lines.append(
            "\n判定规则：evidence 全部通过的需求，除非其描述与所登记动作"
            "明显无关，应判 passed=true；存在验证失败动作的需求判 "
            "passed=false，reason 引用上面的 detail；需求明显是动作类"
            "（发布/上线/修改线上内容）却没有任何 evidence 条目的，判 "
            "passed=false，reason 注明'动作无可验证证据'。\n"
        )
        return "\n".join(lines)

    def _contract_spec_path(self) -> str | None:
        """Return the api_spec.json contract path, if it exists.

        Returns:
            `str | None`:
                Absolute path to ``shared/contracts/api_spec.json`` when
                present, else ``None``.
        """
        if not self._shared_dir:
            return None
        path = os.path.join(
            self._shared_dir, "contracts", "api_spec.json",
        )
        return path if os.path.exists(path) else None

    def _has_api_contract(self) -> bool:
        """Whether the project declares any API endpoints in its contract.

        Returns:
            `bool`:
                True when ``shared/contracts/api_spec.json`` exists and
                has a non-empty ``paths`` mapping.  False for missing
                specs and for the ghost-owner fix's empty skeleton
                ``{"paths": {}}`` (docs / pure-frontend projects).
        """
        if not getattr(self, "_shared_dir", None):
            # No shared dir (unit tests / degraded contexts): keep
            # legacy behavior — api component stays counted.
            return True
        spec_path = self._contract_spec_path()
        if not spec_path:
            return False
        try:
            with open(spec_path, encoding="utf-8") as fh:
                spec = json.load(fh)
            return bool(isinstance(spec, dict) and spec.get("paths"))
        except Exception:
            # Unreadable contract: keep legacy behavior (api counted)
            return True

    def _load_contracts_section(self, max_chars: int = 4000) -> str:
        """Load all contract files from shared/contracts/ as markdown.

        Reads every file in the contracts directory (not just
        api_spec.json) so that agent-added contracts are included.

        Returns:
            Formatted markdown string, or empty string if no contracts.
        """
        if not self._shared_dir:
            return ""
        contracts_dir = os.path.join(self._shared_dir, "contracts")
        if not os.path.isdir(contracts_dir):
            return ""

        parts: list[str] = []
        total = 0
        try:
            for fname in sorted(os.listdir(contracts_dir)):
                fpath = os.path.join(contracts_dir, fname)
                if not os.path.isfile(fpath) or fname.startswith("_"):
                    continue
                with open(fpath, encoding="utf-8") as f:
                    content = f.read().strip()
                if not content:
                    continue
                ext = os.path.splitext(fname)[1]
                lang = "json" if ext == ".json" else "markdown"
                chunk = f"### {fname}\n```{lang}\n{content}\n```"
                if total + len(chunk) > max_chars:
                    break
                parts.append(chunk)
                total += len(chunk)
        except Exception:
            pass
        return "\n\n".join(parts)

    def _build_reference_context(self) -> str:
        """Build reference materials context for acceptance prompt.

        Reads the references index and prototype summaries so the
        acceptance validator can check deliverables against original
        user documents and design prototypes.

        Returns:
            Prompt section string (may be empty if no materials exist).
        """
        parts: list[str] = []

        refs_index = os.path.join(
            self._shared_dir, "references", "_index.md"
        )
        if os.path.isfile(refs_index):
            try:
                with open(refs_index, encoding="utf-8") as f:
                    index_content = f.read()
                parts.append(
                    "## User Reference Materials\n\n"
                    "The user provided the following reference documents. "
                    "Verify that the delivered code fulfills requirements "
                    "and constraints described in these documents.\n\n"
                    f"{index_content}\n"
                )
                audit_directive = _build_material_audit_directive(
                    index_content,
                )
                if audit_directive:
                    parts.append(audit_directive)
            except OSError:
                pass

        proto_dir = os.path.join(self._shared_dir, "prototypes")
        if os.path.isdir(proto_dir):
            proto_files = [
                f for f in os.listdir(proto_dir) if f.endswith(".md")
            ]
            if proto_files:
                proto_parts = []
                for pf in proto_files[:5]:
                    try:
                        with open(
                            os.path.join(proto_dir, pf), encoding="utf-8"
                        ) as f:
                            proto_parts.append(f.read()[:2000])
                    except OSError:
                        pass
                if proto_parts:
                    parts.append(
                        "## Design Prototypes\n\n"
                        "UI/UX prototypes from the requirement phase. "
                        "Verify that the frontend implementation matches "
                        "these designs (pages, layout, components).\n\n"
                        + "\n\n---\n\n".join(proto_parts)
                        + "\n"
                    )

        if not parts:
            return ""
        return "\n".join(parts) + "\n"

    # ------------------------------------------------------------------
    # SSE emission
    # ------------------------------------------------------------------

    def _publish_screenshot(
        self, key: str, node_id: str, phase: str,
    ) -> None:
        """Publish a ``screenshot_captured`` event (fire-and-forget).

        Args:
            key (`str`):
                S3 object key of the uploaded screenshot.
            node_id (`str`):
                SSE node identifier (``accept-main``).
            phase (`str`):
                Event phase tag; falls back to ``acceptance_ux``.
        """
        try:
            self.sse._publish(
                "screenshot_captured",
                {
                    "url": key,
                    "phase": phase or "acceptance_ux",
                    "node_id": node_id,
                    "inner_round_number": self.current_inner_round,
                    "ts": time.time(),
                },
            )
        except Exception:
            pass

    def _capture_screenshots_from_evt(
        self,
        evt: dict[str, Any],
        *,
        node_id: str,
        phase: str = "acceptance_ux",
    ) -> None:
        """Extract & publish screenshots from a user/tool_result event.

        Two channels:

        1. Inline base64 ``image`` blocks — Playwright MCP sometimes
           returns the screenshot inline in the tool result.
        2. ``*.png`` file paths echoed in tool_result TEXT that exist on
           disk — ``browser_take_screenshot`` usually saves to a file
           and only mentions the path. Each path is uploaded once.

        Fire-and-forget: failures must never break the validation flow.

        Args:
            evt (`dict[str, Any]`):
                One parsed stream-json event from the CLI runner.
            node_id (`str`):
                SSE node identifier (``accept-main``).
            phase (`str`, optional):
                Event phase tag for the published events.
        """
        if evt.get("type") != "user" or not evt.get("message"):
            return
        seen = getattr(self, "_screenshot_paths_seen", None)
        if seen is None:
            seen = set()
            self._screenshot_paths_seen = seen
        round_id = getattr(self.sse, "execution_round_id", "unknown")
        content = evt["message"].get("content", [])
        if not isinstance(content, list):
            return
        for block in content:
            if not (
                isinstance(block, dict)
                and block.get("type") == "tool_result"
            ):
                continue
            tr_content = block.get("content", "")
            texts: list[str] = []
            if isinstance(tr_content, list):
                for b in tr_content:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") == "image":
                        src = b.get("source", {})
                        if src.get("type") != "base64":
                            continue
                        try:
                            data = base64.b64decode(src.get("data", ""))
                            key = _make_screenshot_key(
                                round_id,
                                self.current_inner_round,
                                time.time(),
                            )
                            if upload_to_s3 is not None:
                                upload_to_s3(data, key, "image/png")
                            self._publish_screenshot(key, node_id, phase)
                        except Exception:
                            pass
                    elif b.get("type") == "text":
                        texts.append(b.get("text", ""))
            elif isinstance(tr_content, str):
                texts.append(tr_content)

            for txt in texts:
                for hit in re.findall(r"[\w./~-]*/[\w.-]+\.png\b", txt):
                    path = (
                        hit if os.path.isabs(hit)
                        else os.path.join(
                            getattr(self.workspace, "repo_dir", "")
                            or "",
                            hit,
                        )
                    )
                    if path in seen or not os.path.isfile(path):
                        continue
                    seen.add(path)
                    try:
                        with open(path, "rb") as fh:
                            data = fh.read()
                        if not data:
                            continue
                        key = _make_screenshot_key(
                            round_id,
                            self.current_inner_round,
                            time.time(),
                        )
                        if upload_to_s3 is not None:
                            upload_to_s3(data, key, "image/png")
                        self._publish_screenshot(key, node_id, phase)
                    except Exception:
                        pass

    def _emit_sse(
        self,
        evt: dict[str, Any],
        text_chunks: list[str],
        node_id: str,
        agent_name: str,
        phase: str = "",
    ) -> None:
        """Parse a single stream-json event and emit SSE for observability."""
        evt_type = evt.get("type", "")

        if evt_type == "assistant" and evt.get("message"):
            content = evt["message"].get("content", [])
            if isinstance(content, str):
                if content:
                    text_chunks.append(content)
                    self.sse.on_agent_status(
                        node_id, agent_name, "working",
                        message=f"[{agent_name}] [thinking]{content[:300]}",
                        phase=phase,
                        inner_round=self.current_inner_round,
                    )
                return

            for block in content:
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type", "")

                if block_type == "text":
                    text = block.get("text", "")
                    if text:
                        text_chunks.append(text)
                        self.sse.on_agent_status(
                            node_id, agent_name, "working",
                            message=(
                                f"[{agent_name}] [thinking]"
                                f"{text[:300]}"
                            ),
                            phase=phase,
                            inner_round=self.current_inner_round,
                        )
                elif block_type == "tool_use":
                    tool_name = block.get("name", "unknown")
                    tool_input = block.get("input", {})
                    desc = _format_tool_desc(tool_name, tool_input)
                    self.sse.on_tool_event(
                        node_id, agent_name,
                        tool_name, desc,
                        subtype="tool_call",
                        phase=phase,
                        inner_round=self.current_inner_round,
                    )

        elif evt_type == "user" and evt.get("message"):
            content = evt["message"].get("content", [])
            # Screenshot pipeline (inline base64 + on-disk png paths) —
            # once per event; shared with the ClaudeRunner on_raw_event
            # path via _capture_screenshots_from_evt.
            self._capture_screenshots_from_evt(
                evt, node_id=node_id, phase=phase,
            )
            for block in content:
                if (
                    isinstance(block, dict)
                    and block.get("type") == "tool_result"
                ):
                    is_error = block.get("is_error", False)
                    # Extract tool_result text for scoring context
                    tr_content = block.get("content", "")
                    if isinstance(tr_content, list):
                        tr_text = "\n".join(
                            b.get("text", "")
                            for b in tr_content
                            if isinstance(b, dict) and b.get("type") == "text"
                        )
                    elif isinstance(tr_content, str):
                        tr_text = tr_content
                    else:
                        tr_text = ""
                    if tr_text:
                        # Cap each tool result to avoid bloating context
                        text_chunks.append(tr_text[:2000])
                    self.sse.on_tool_event(
                        node_id, agent_name,
                        "", f"Result: {'error' if is_error else 'ok'}",
                        subtype="tool_result",
                        success=not is_error,
                        phase=phase,
                        inner_round=self.current_inner_round,
                    )

        elif evt_type == "result":
            result_text = evt.get("result", "")
            if isinstance(result_text, str) and result_text:
                text_chunks.append(result_text)

    # ------------------------------------------------------------------
    # Report generation
    # ------------------------------------------------------------------

    def _upload_report(
        self,
        validation_text: str,
        acceptance: dict[str, Any],
        requirements_block: str,
    ) -> str:
        """Generate Markdown acceptance report and upload to S3.

        Args:
            validation_text: Raw text output from the validation CLI.
            acceptance: Structured acceptance result dict.
            requirements_block: Formatted requirements text.

        Returns:
            S3 key of the uploaded report, or empty string on failure.
        """
        # Upload using direct cloud SDK — container may not have backend.cloud_storage
        def _upload_bytes(key: str, data: bytes, content_type: str) -> bool:
            try:
                from backend.cloud_storage import upload_object
                return upload_object(key, data, content_type)
            except ImportError:
                pass
            # Fallback: direct OSS/S3 upload (for container environment)
            provider = os.environ.get("CLOUD_PROVIDER", "aws")
            try:
                if provider == "aliyun":
                    import oss2
                    auth = oss2.Auth(
                        os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_ID", ""),
                        os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_SECRET", ""),
                    )
                    bucket = oss2.Bucket(
                        auth,
                        os.environ.get("OSS_ENDPOINT", "https://oss-cn-hangzhou.aliyuncs.com"),
                        os.environ.get("OSS_BUCKET_NAME", os.environ.get("S3_BUCKET", "pro-hive")),
                    )
                    bucket.put_object(key, data, headers={"Content-Type": content_type})
                    return True
                else:
                    import boto3
                    s3 = boto3.client("s3")
                    s3.put_object(
                        Bucket=os.environ.get("S3_BUCKET", "hivecore-media-1766251565"),
                        Key=key, Body=data, ContentType=content_type,
                    )
                    return True
            except Exception as exc:
                logger.warning("Report upload failed: %s", exc)
                return False

        score = acceptance.get("score", 0)
        status = acceptance.get("status", "unknown")
        # Three-state: measurement_invalid leaves score=None → "N/A".
        score_pct = self._fmt_score_pct(score)

        lines = [
            "# 验收报告",
            "",
            f"**总分**: {score_pct} | **状态**: {status}",
            "",
            "---",
            "",
            "## 需求",
            "",
            requirements_block,
            "",
        ]

        # Per-requirement results
        per_req = acceptance.get("per_requirement", {})
        if per_req:
            lines.append("## 各需求验收结果")
            lines.append("")
            lines.append("| 需求 | 得分 | 通过 | 说明 |")
            lines.append("|------|------|------|------|")
            for rid, rdata in per_req.items():
                if not isinstance(rdata, dict) or rid == "scaffold":
                    continue
                rscore = rdata.get("score", 0)
                if isinstance(rscore, float) and rscore <= 1:
                    rscore = int(rscore * 100)
                passed = "✅" if rdata.get("passed") else "❌"
                reason = rdata.get("reason", "").replace("|", "\\|")
                lines.append(f"| {rid} | {rscore}% | {passed} | {reason} |")
            lines.append("")

        # Checks
        checks = acceptance.get("checks", [])
        if checks:
            lines.append("## 检查项")
            lines.append("")
            lines.append("| 检查 | 阶段 | 通过 | 说明 |")
            lines.append("|------|------|------|------|")
            for c in checks:
                name = c.get("name", "")
                phase = c.get("phase", "")
                passed = "✅" if c.get("passed") else "❌"
                reason = c.get("reason", "").replace("|", "\\|")
                lines.append(f"| {name} | {phase} | {passed} | {reason} |")
            lines.append("")

        # UX
        ux = acceptance.get("user_experience", {})
        if ux:
            ux_score = ux.get("score", "N/A")
            if isinstance(ux_score, float) and ux_score <= 1:
                ux_score = int(ux_score * 100)
            lines.append(f"## 用户体验 (得分: {ux_score}%)")
            lines.append("")
            if ux.get("environment"):
                lines.append(f"**验证工具**: {ux['environment']}")
                lines.append("")
            for finding in ux.get("findings", []):
                lines.append(f"- {finding}")
            for issue in ux.get("visual_issues", []):
                lines.append(f"- ⚠️ {issue}")
            lines.append("")

        # Recommendations
        recs = acceptance.get("recommendations", [])
        if recs:
            lines.append("## 改进建议")
            lines.append("")
            for rec in recs:
                lines.append(f"- {rec}")
            lines.append("")

        # Raw validation output (truncated)
        if validation_text.strip():
            lines.append("## 详细验证过程")
            lines.append("")
            lines.append("```")
            lines.append(validation_text[-4000:])
            lines.append("```")

        md_content = "\n".join(lines)

        tenant_id = self.config.get("tenant_id", "")
        project_id = self.config.get("project_id", "")
        execution_round_id = self.config.get("execution_round_id", "")
        round_num = self.config.get("_current_round", 1)
        key = (
            f"deliveries/{tenant_id}/{project_id}/"
            f"{execution_round_id}/"
            f"reports/acceptance_report_round{round_num}_{status}.md"
        )

        try:
            if _upload_bytes(
                key, md_content.encode("utf-8"), "text/markdown; charset=utf-8",
            ):
                logger.info("Acceptance report uploaded: %s", key)
                return key
            return ""
        except Exception as exc:
            logger.warning("Failed to upload acceptance report: %s", exc)
            return ""

        # NOTE: We do NOT register an ExecutionArtifact row here. ``execution.*``
        # is a Django app that lives in the ECS process — the ECI container
        # this code runs inside has no Django runtime. Celery's
        # ``orchestration.tasks._save_acceptance_report_artifact`` reads
        # ``acceptance["report_s3_key"]`` after the round returns and creates
        # the ExecutionArtifact row there. Desk then falls back to
        # ``storage.get_artifact_content()`` which downloads the markdown
        # from OSS using the stored ``s3_key``.

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _v164_dump_bad_chunk(
        self,
        *,
        chunk_idx: int,
        chunk_total: int,
        chunk_req_ids: list[str],
        chunk_data: dict,
        chunk_response,
    ) -> None:
        """Forensic dump when a v117-D chunk returns non-list `results`.

        Writes two artifacts:
        1) WARNING log with truncated reprs (always visible).
        2) Best-effort OSS upload of full chunk_data + raw content blocks
           so we can inspect exactly what DashScope returned.
        """
        import json as _json

        # Build forensic record
        results_val = chunk_data.get("results") if isinstance(chunk_data, dict) else None
        record = {
            "round_id": self.config.get("execution_round_id", ""),
            "project_id": self.config.get("project_id", ""),
            "tenant_id": self.config.get("tenant_id", ""),
            "round_num": self.config.get("_current_round", 0),
            "chunk_idx": chunk_idx,
            "chunk_total": chunk_total,
            "chunk_req_ids": chunk_req_ids,
            "results_type": type(results_val).__name__,
            "results_repr_8k": repr(results_val)[:8000],
            "chunk_data_keys": (
                list(chunk_data.keys()) if isinstance(chunk_data, dict) else None
            ),
            "raw_content_blocks": [
                {
                    "type": getattr(b, "type", None),
                    "name": getattr(b, "name", None),
                    "input_type": type(getattr(b, "input", None)).__name__,
                    "input_repr_8k": repr(getattr(b, "input", None))[:8000],
                }
                for b in (getattr(chunk_response, "content", []) or [])
            ],
        }

        # Always log a short version
        logger.warning(
            "[v164] v117-D chunk %d/%d returned non-list results "
            "(type=%s, len_repr=%d, req_ids=%s); "
            "results_preview=%s",
            chunk_idx + 1, chunk_total,
            type(results_val).__name__,
            len(repr(results_val)),
            chunk_req_ids,
            repr(results_val)[:600],
        )

        # Best-effort OSS dump
        try:
            tenant_id = self.config.get("tenant_id", "")
            project_id = self.config.get("project_id", "")
            execution_round_id = self.config.get("execution_round_id", "")
            round_num = self.config.get("_current_round", 0)
            key = (
                f"deliveries/{tenant_id}/{project_id}/"
                f"{execution_round_id}/diagnostics/"
                f"v164_chunk_dump_r{round_num}_c{chunk_idx + 1}.json"
            )
            payload = _json.dumps(
                record, ensure_ascii=False, indent=2, default=str,
            ).encode("utf-8")
            self._v164_oss_put(key, payload)
        except Exception as exc:
            logger.warning("[v164] dump upload failed: %s", exc)

    @staticmethod
    def _v164_oss_put(key: str, data: bytes) -> bool:
        """Minimal aliyun OSS put for v164 forensic dump.

        Mirrors the fallback path in _upload_report's _upload_bytes.
        AWS S3 path omitted — current prod is aliyun only.
        """
        provider = os.environ.get("CLOUD_PROVIDER", "aws")
        try:
            if provider == "aliyun":
                import oss2
                auth = oss2.Auth(
                    os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_ID", ""),
                    os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_SECRET", ""),
                )
                bucket = oss2.Bucket(
                    auth,
                    os.environ.get(
                        "OSS_ENDPOINT",
                        "https://oss-cn-hangzhou.aliyuncs.com",
                    ),
                    os.environ.get(
                        "OSS_BUCKET_NAME",
                        os.environ.get("S3_BUCKET", "pro-hive"),
                    ),
                )
                bucket.put_object(
                    key, data,
                    headers={"Content-Type": "application/json; charset=utf-8"},
                )
                logger.info("[v164] forensic dump uploaded: %s", key)
                return True
        except Exception as exc:
            logger.warning("[v164] OSS put failed (%s): %s", key, exc)
        return False

    @staticmethod
    def _build_artifact_desc(
        artifact_type: str,
        deliverables: list,
    ) -> str:
        """Build artifact description string for prompts."""
        artifact_desc = ""
        if artifact_type:
            artifact_desc = f"**Artifact type**: {artifact_type}\n"
        if deliverables:
            dl_lines = []
            for d in deliverables[:10]:
                if isinstance(d, dict):
                    dl_lines.append(
                        f"- {d.get('name', '?')} "
                        f"({d.get('format', '?')}): "
                        f"{d.get('description', '')}"
                    )
                else:
                    dl_lines.append(f"- {d}")
            artifact_desc += (
                "**Expected deliverables**:\n"
                + "\n".join(dl_lines)
                + "\n"
            )
        return artifact_desc

    @staticmethod
    def _is_frontend_only_project(per_req: dict) -> bool:
        """Detect if all requirements are frontend/UI work.

        Used by the overall-score gate: a pure frontend project (e.g.
        React + localStorage) has no backend API to validate, so a
        missing UX phase shouldn't drag the score down to 0.70.

        Args:
            per_req (`dict`):
                Acceptance per_requirement dict (req_id → entry).

        Returns:
            `bool`:
                True if every requirement's owner is in {"frontend", "ui"}
                and at least one explicit frontend/ui owner exists.
                False if any requirement has non-frontend owner, or if
                per_req is empty / has no recognizable owners.
        """
        if not per_req:
            return False
        frontend_owners = {"frontend", "ui"}
        has_explicit_fe = False
        for entry in per_req.values():
            owner = (entry or {}).get("owner", "").strip().lower()
            if not owner:
                continue
            if owner not in frontend_owners:
                return False
            has_explicit_fe = True
        return has_explicit_fe

    @staticmethod
    def _anchor_ux_verdict(verdict: dict, ux_report: str) -> dict:
        """Drop UX verdict issues whose evidence is not in the report.

        The extraction LLM occasionally hallucinates issues (v153: fake
        anchors).  Every issue must carry an ``evidence`` string that
        appears verbatim (after strip) in ``ux_report``; issues that fail
        this check are dropped and logged.  Returns a normalised verdict
        dict with only anchored issues.

        Args:
            verdict (`dict`):
                Raw ``ux_verdict`` tool_use input.
            ux_report (`str`):
                The free-form UX validation report the verdict was
                extracted from.

        Returns:
            `dict`:
                ``{"blocking", "issues", "pages_verified", "flows_passed",
                "unanchored_dropped"}`` with issues filtered to anchored
                ones only.
        """
        report = ux_report or ""
        raw_issues = verdict.get("issues") if isinstance(verdict, dict) else None
        if not isinstance(raw_issues, list):
            raw_issues = []
        kept: list[dict] = []
        for issue in raw_issues:
            if not isinstance(issue, dict):
                continue
            evidence = str(issue.get("evidence") or "").strip()
            if evidence and evidence in report:
                kind = str(issue.get("kind") or "").strip().lower()
                if kind not in ("product", "validator"):
                    kind = "product"
                issue["kind"] = kind
                kept.append(issue)
            else:
                logger.warning(
                    "[ux-verdict] dropping unanchored issue "
                    "(evidence not in report): %s",
                    evidence[:80] if evidence else "<empty>",
                )
        return {
            "blocking": (
                bool(verdict.get("blocking"))
                if isinstance(verdict, dict) else False
            ),
            "issues": kept,
            "pages_verified": (
                int(verdict.get("pages_verified") or 0)
                if isinstance(verdict, dict) else 0
            ),
            "flows_passed": (
                int(verdict.get("flows_passed") or 0)
                if isinstance(verdict, dict) else 0
            ),
            "score": _coerce_ux_score(
                verdict.get("score") if isinstance(verdict, dict) else None,
            ),
            "unanchored_dropped": len(raw_issues) - len(kept),
        }

    async def _extract_ux_verdict(
        self, ux_report: str, llm_config: dict,
    ) -> dict | None:
        """Two-pass extraction of a structured UX blocker verdict.

        The ux-validation phase produces a free-form prose report.  A
        naive substring scan false-positived on negated statements ("无
        console error" contained "console error") and crushed healthy
        deliveries.  Instead, a dedicated forced ``tool_use`` call
        (thinking disabled, so DashScope qwen honours ``tool_choice``)
        distils the prose into structured issues, each anchored to a
        verbatim evidence quote.

        The call is retried once on failure.  On persistent failure the
        method returns ``None`` and the caller records
        ``ux_verdict_unavailable`` (no clamp — a broken extraction is not
        a failed delivery).

        Args:
            ux_report (`str`):
                Free-form UX validation report text.
            llm_config (`dict`):
                Fallback LLM config when acceptance-specific config is
                absent.

        Returns:
            `dict | None`:
                Anchored verdict dict (see :func:`_anchor_ux_verdict`), or
                ``None`` when the extraction call is unavailable.
        """
        if not (ux_report or "").strip():
            return {
                "blocking": False, "issues": [],
                "pages_verified": 0, "flows_passed": 0,
                "score": None,
                "unanchored_dropped": 0,
            }

        import anthropic

        accept_cfg = self.config.get("acceptance_llm_config") or llm_config or {}
        base_url = accept_cfg.get("anthropic_base_url", "")
        api_key = accept_cfg.get("anthropic_api_key", "")
        model = (
            accept_cfg.get("scoring_model")
            or accept_cfg.get("model", "")
        )
        if not base_url or not api_key or not model:
            logger.warning(
                "[ux-verdict] LLM config incomplete — verdict unavailable",
            )
            return None

        client = anthropic.AsyncAnthropic(base_url=base_url, api_key=api_key)
        prompt = (
            "你是一个 UX 报告结构化提炼引擎。下面是一份自然语言的 UX 验收报告。\n"
            "调用 `ux_verdict` 工具，把报告里描述的用户可见问题提炼成结构化数据。\n\n"
            "**硬约束**：\n"
            "- 每条 issue 的 `evidence` 必须是报告原文里**逐字**出现的片段"
            "（可整段截取），不得改写、不得编造。\n"
            "- 报告里明确说\"没有 / 无 / 正常 / 成功\"的项，**不是** issue。\n"
            "  例如报告写\"无 console error、首页加载成功\"时，不要产出任何 issue。\n"
            "- `kind`：产品缺陷（白屏/崩溃/编译错误/功能缺失/无法访问）填 "
            "'product'；验收器自身故障（浏览器崩溃、Playwright/MCP 超时、"
            "DNS 拒绝）填 'validator'。\n"
            "- `blocking` 仅当存在 product 类致命问题时为 true。\n\n"
            f"## UX 验收报告\n\n{(ux_report or '')[-6000:]}\n\n"
            # Tail anchor against qwen tool-call drift (2026-07-22, 同族
            # 于 _ask_agent 尾锚定 commit 35e1cc18)。ux_verdict 已 forced
            # tool_choice 相对稳定,同族加固成本为零。
            "【结束方式】你必须调用 `ux_verdict` 工具提交结构化结果,"
            "这是本次回复唯一允许的结束方式,不要输出任何其它文字。\n"
        )
        create_kwargs = dict(
            model=model,
            max_tokens=2048,
            messages=[{"role": "user", "content": prompt}],
            tools=[_UX_VERDICT_TOOL],
            tool_choice={"type": "tool", "name": "ux_verdict"},
            thinking={"type": "disabled"},
        )

        last_exc: Exception | None = None
        for _attempt in range(2):
            try:
                resp = await asyncio.wait_for(
                    client.messages.create(**create_kwargs), timeout=60,
                )
                tool_input = _merge_tool_use_blocks(resp.content, "ux_verdict")
                if not tool_input:
                    raise ValueError("no ux_verdict tool_use block in response")
                from orchestration.container_orchestrator import (
                    _unwrap_tool_input,
                )
                tool_input = _unwrap_tool_input(tool_input)
                if not isinstance(tool_input, dict):
                    tool_input = json.loads(tool_input)
                return self._anchor_ux_verdict(tool_input, ux_report)
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                logger.warning(
                    "[ux-verdict] extraction attempt %d/2 failed: %s",
                    _attempt + 1, exc,
                )
        logger.warning(
            "[ux-verdict] extraction unavailable after retry: %s", last_exc,
        )
        return None

    async def _extract_api_results(
        self, api_report: str, llm_config: dict,
    ) -> list[dict] | None:
        """Forced-tool_use extraction of structured api results.

        The api-validation phase is an agentic curl runner; asking it to
        also emit a fenced ``api_results`` block is only a soft constraint
        and qwen frequently omits it ("[P1] no api_results block").  This
        second pass distils the free-form report into a guaranteed
        structured list via a forced ``tool_use`` call (thinking disabled,
        so DashScope qwen honours ``tool_choice`` — same pattern as
        :meth:`_extract_ux_verdict`).

        Args:
            api_report (`str`):
                Free-form api-validation report text.
            llm_config (`dict`):
                Fallback LLM config when acceptance-specific config is
                absent.

        Returns:
            `list[dict] | None`:
                A list of ``{"method", "url", "status", "expected_status"}``
                entries, or ``None`` when the extraction is unavailable.
        """
        if not (api_report or "").strip():
            return None

        import anthropic

        accept_cfg = self.config.get("acceptance_llm_config") or llm_config or {}
        base_url = accept_cfg.get("anthropic_base_url", "")
        api_key = accept_cfg.get("anthropic_api_key", "")
        model = (
            accept_cfg.get("scoring_model")
            or accept_cfg.get("model", "")
        )
        if not base_url or not api_key or not model:
            logger.warning(
                "[api-results] LLM config incomplete — extraction unavailable",
            )
            return None

        client = anthropic.AsyncAnthropic(base_url=base_url, api_key=api_key)
        prompt = (
            "你是一个 API 测试报告结构化提炼引擎。下面是一份自然语言的 API "
            "验收报告。\n"
            "调用 `api_results` 工具，逐个端点提炼出**实测**到的结果。\n\n"
            "**硬约束**：\n"
            "- 只提炼报告里真实 curl 测过的端点，**不要**把叙述里提到的状态码"
            "（如\"修复了那个 500\"）当成实测结果。\n"
            "- 每条记录必须同时给出 `status`（实测状态码）和 "
            "`expected_status`（该次调用**预期**的状态码）。\n"
            "- 负向测试（故意测错误处理）的 expected_status 写你预期命中的错误码"
            "（如 404/400/401/422），这样预期内的 4xx 不算失败。\n\n"
            f"## API 验收报告\n\n{(api_report or '')[-6000:]}\n\n"
            # Tail anchor against qwen tool-call drift (2026-07-22, 同族
            # 于 _ask_agent 尾锚定 commit 35e1cc18)。生产多次 "no
            # api_results block or tool_use" — 提炼调用本身也会飘,显式
            # 声明工具调用是唯一收尾方式。
            "【结束方式】你必须调用 `api_results` 工具提交结构化结果,"
            "这是本次回复唯一允许的结束方式,不要输出任何其它文字。\n"
        )
        create_kwargs = dict(
            model=model,
            max_tokens=2048,
            messages=[{"role": "user", "content": prompt}],
            tools=[_API_RESULTS_TOOL],
            tool_choice={"type": "tool", "name": "api_results"},
            thinking={"type": "disabled"},
        )

        last_exc: Exception | None = None
        for _attempt in range(2):
            try:
                resp = await asyncio.wait_for(
                    client.messages.create(**create_kwargs), timeout=60,
                )
                tool_input = _merge_tool_use_blocks(resp.content, "api_results")
                if not tool_input:
                    raise ValueError("no api_results tool_use block")
                from orchestration.container_orchestrator import (
                    _unwrap_tool_input,
                )
                tool_input = _unwrap_tool_input(tool_input)
                if not isinstance(tool_input, dict):
                    tool_input = json.loads(tool_input)
                endpoints = tool_input.get("endpoints")
                if not isinstance(endpoints, list):
                    raise ValueError("endpoints missing or not a list")
                normalized: list[dict] = []
                for ep in endpoints:
                    if not isinstance(ep, dict):
                        continue
                    normalized.append({
                        "method": str(ep.get("method", "")).upper(),
                        "url": ep.get("path") or ep.get("url") or "",
                        "status": ep.get("status"),
                        "expected_status": ep.get("expected_status"),
                    })
                return normalized
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                logger.warning(
                    "[api-results] extraction attempt %d/2 failed: %s",
                    _attempt + 1, exc,
                )
        logger.warning(
            "[api-results] extraction unavailable after retry: %s", last_exc,
        )
        return None

    def _apply_canonical_req_ids(
        self, acceptance: dict[str, Any], current_req_ids: list[str],
    ) -> None:
        """Pin per-req results to round 1's canonical requirement set.

        On the first round (no persisted baseline) this establishes the
        canonical set from ``current_req_ids``.  On later rounds it drops
        any ``per_requirement`` entry whose id is not in the canonical set
        so drifted / churned ids cannot dilute the requirement average.
        Extra ids are dropped individually — the result is never rejected
        wholesale.

        Args:
            acceptance (`dict[str, Any]`):
                The scored acceptance dict (mutated in place).
            current_req_ids (`list[str]`):
                Requirement ids assembled for this round.
        """
        shared = getattr(self, "_shared_dir", None)
        canonical = _load_canonical_req_ids(shared)
        if canonical is None:
            # First round establishes the canonical universe.
            _write_canonical_req_ids(
                shared, current_req_ids,
                round_num=int(self.config.get("_current_round", 1) or 1),
            )
            return
        per_req = acceptance.get("per_requirement")
        if not isinstance(per_req, dict):
            return
        dropped = [rid for rid in list(per_req) if rid not in canonical]
        for rid in dropped:
            per_req.pop(rid, None)
        if dropped:
            acceptance["noncanonical_req_dropped"] = dropped
            logger.warning(
                "[req-canonical] dropped %d per-req result(s) not in the "
                "round-1 canonical set (round=%s): %s",
                len(dropped),
                self.config.get("_current_round"),
                dropped[:10],
            )

    def _recalculate_score(
        self,
        acceptance: dict[str, Any],
        ux_report: str = "",
        api_report: str = "",
    ) -> None:
        """Deterministic score calculation from per-requirement data.

        Formula (with api_score):
            requirement_avg = mean(per_requirement scores)  [40% weight]
            api_score       = acceptance.get("api_score")   [30% weight]
            ux_score        = from user_experience           [30% weight]
            overall         = 0.4 * req_avg + 0.3 * api + 0.3 * ux

        Fallback (no api_score):
            overall = 0.7 * requirement_avg + 0.3 * ux_score

        If ux_score is missing (no browser validation), it defaults to 0
        and overall is capped at 70%.

        Status thresholds:
            >= 0.90 → passed
            >= 0.50 → partial
            <  0.50 → failed
        """
        # Three-state measurement guard.  When the UX measurement itself
        # is unusable (runner crashed, retries exhausted), do NOT apply
        # the ux=40 / per_req-empty downgrades — a broken measurement is
        # not a failed delivery.  Force a distinct status so the
        # orchestrator re-measures instead of reverting on a phantom
        # regression, and leave the score unset (None) so the prior best
        # is not overwritten.
        if acceptance.get("measurement_valid") is False:
            acceptance["status"] = "measurement_invalid"
            acceptance["score"] = None
            logger.warning(
                "[measurement-invalid] UX measurement unusable (%s) — "
                "skipping score downgrade, status=measurement_invalid",
                acceptance.get("measurement_invalid_reason", ""),
            )
            return

        # v102 T5: collect all applicable caps first, apply strictest.
        # Previously, per_req-empty branch returned early at 0.70,
        # bypassing the UX-network cap (0.20/0.30).  A round with
        # BOTH signals failing (LLM toolcall empty AND UX captured
        # no network) stayed at 0.70 despite zero trustworthy
        # evidence.  Now: proposed_caps = [(value, reason_key, note)]
        # and final score = min(original, strictest_cap[0]).
        proposed_caps: list[tuple[float, str, str]] = []

        per_req = acceptance.get("per_requirement", {})
        if not per_req:
            # per_requirement empty usually means the LLM tool_use call
            # failed (DashScope rate-limit, schema mismatch, empty
            # result).  In v93 (8ee5f094) this let the LLM's subjective
            # overall score pass through untouched — a round scored 92%
            # with zero per-req evidence and shipped as "passed".
            proposed_caps.append((
                0.70,
                "per_req_empty_cap",
                "per_requirement empty (LLM toolcall failed or "
                "returned no results) — overall capped at 0.70 to "
                "avoid false-positive passed",
            ))

        # v114-3: The ux_network_no_capture (0.20) and ux_network_all_mock
        # (0.30) flat caps have been REMOVED from this method and
        # migrated to the v113-B diagnostic cap path in
        # _post_process_per_requirement. We still compute net_info here
        # so downstream _classify_ux_failure can consume acceptance["ux_network"]
        # as a trigger signal.
        ux_report = ux_report or ""
        contracts: list[dict] = []
        try:
            contract_path = os.path.join(
                self._shared_dir or "", "contracts", "api_spec.json",
            )
            if self._shared_dir and os.path.exists(contract_path):
                with open(contract_path, encoding="utf-8") as _cf:
                    _loaded = json.load(_cf)
                if isinstance(_loaded, list):
                    contracts = [
                        c for c in _loaded if isinstance(c, dict)
                    ]
                elif isinstance(_loaded, dict):
                    contracts = [_loaded]
        except (AttributeError, OSError, ValueError, TypeError):
            contracts = []
        # P2: prefer raw Playwright captures from the MCP-Hook log over the
        # LLM-transcribed NETWORK: lines in ux_report.
        _hook_net = _extract_network_from_hook_log()
        net_info = _analyze_ux_network(
            ux_report, contracts, hook_network_text=_hook_net,
        )
        acceptance["ux_network"] = net_info

        # Apply strictest cap (smallest value) across all signals.
        if proposed_caps:
            original = acceptance.get("score", 0)
            if isinstance(original, (int, float)):
                strictest = min(proposed_caps, key=lambda t: t[0])
                if original > strictest[0]:
                    acceptance["score"] = strictest[0]
                    acceptance["ux_network_cap_reason"] = strictest[2]
                    acceptance["recalc_note"] = strictest[2]
                    logger.warning(
                        "Score capped: %.2f → %.2f (reason: %s)",
                        original, strictest[0], strictest[1],
                    )

        # per_req empty → force partial and return; the weighted
        # scoring below needs req_scores which we don't have.
        if not per_req:
            acceptance["status"] = "partial"
            return

        # Requirement scores (average)
        req_scores = []
        for rid, rdata in per_req.items():
            if isinstance(rdata, dict):
                s = rdata.get("score", 0)
                if isinstance(s, (int, float)):
                    req_scores.append(min(s, 1.0))

        if not req_scores:
            return

        req_avg = sum(req_scores) / len(req_scores)

        # API score (0-100 or 0-1)
        api_raw = acceptance.get("api_score")
        # No-API projects (docs / pure frontend): the contract is either
        # absent or the ghost-owner fix's empty skeleton {"paths": {}}.
        # Any api_score here is a subjective invention (LLM guess or
        # negative probes against endpoints that were never contracted),
        # so strip the component entirely instead of scoring it 0 —
        # otherwise a healthy doc delivery gets 0.3 of its weight zeroed
        # (789 regression sample).
        # 问题C: the contract file is a single, brittle witness — it can
        # be transiently missing (not yet published, wiped between
        # phases) while the delivery genuinely exposes a working API.
        # The api-validation phase measuring real endpoint calls
        # (total>0) is far stronger evidence that this IS an API project,
        # so honour it over the absent contract and keep the api
        # component.  Only strip when neither the contract nor a positive
        # validation count vouches for an API.
        _strip_stats = getattr(self, "_last_api_validation_stats", None) or {}
        _strip_total = _strip_stats.get("total", 0)
        _api_measured = isinstance(_strip_total, int) and _strip_total > 0
        if api_raw is not None and not self._has_api_contract() and (
            not _api_measured
        ):
            logger.info(
                "[api-score] stripped: no api contract paths "
                "(raw=%s) — scoring without api component", api_raw,
            )
            acceptance.pop("api_score", None)
            api_raw = None
            self._last_api_validation_stats = {}
        has_api_score = (
            api_raw is not None
            and isinstance(api_raw, (int, float))
        )
        if has_api_score:
            api_score = api_raw / 100.0 if api_raw > 1 else api_raw
        else:
            api_score = 0.0

        # UX score (from LLM, 0-100 or 0-1)
        # Tool schema returns user_experience: {score: N}, also check
        # legacy ux_score field.
        ux_raw = acceptance.get("ux_score")
        if ux_raw is None:
            ux_obj = acceptance.get("user_experience")
            if isinstance(ux_obj, dict):
                ux_raw = ux_obj.get("score")
        # 问题1b: anchored backfill.  When the dict lost its ux score but
        # the UX report prose still carries an explicit "用户体验 (得分: X%)"
        # / "得分: X%", recover it rather than collapsing overall into the
        # min(req_avg, 0.70) branch (which silently understates the score).
        if ux_raw is None:
            _backfilled = _backfill_ux_score_from_report(ux_report)
            if _backfilled is not None:
                ux_raw = _backfilled
                _ux_obj = acceptance.get("user_experience")
                if not isinstance(_ux_obj, dict):
                    _ux_obj = {}
                    acceptance["user_experience"] = _ux_obj
                _ux_obj["score"] = _backfilled
                acceptance["ux_score_backfilled"] = True
                logger.warning(
                    "[ux-score-backfill] ux score missing from acceptance "
                    "dict; recovered %d%% from report text",
                    _backfilled,
                )
        if ux_raw is not None and isinstance(ux_raw, (int, float)):
            ux_score = ux_raw / 100.0 if ux_raw > 1 else ux_raw
        else:
            # 问题1c: neither the verdict tool nor the report text yielded a
            # ux score.  Keep the existing behaviour (ux_score=0 → the
            # min(req_avg, 0.70) cap) but surface it loudly so a genuine
            # measurement gap is not mistaken for a low-quality delivery.
            ux_score = 0.0  # no UX validation evidence
            logger.warning(
                "[ux-score-missing] no ux score from dict, verdict tool, or "
                "report text — overall will fall back to the req-only "
                "(<=0.70) branch",
            )

        # UX-first scoring: the user's actual experience is the only
        # dimension that reflects whether the delivery is usable.  API
        # tests and requirement self-reports are easily inflated by
        # LLM optimism (seeing a router file ≠ a working endpoint), so
        # they contribute only when UX has already cleared a floor.
        #
        # Weights: 50% ux + 30% api + 20% req.  UX is also a gate:
        # below 0.80 the delivery cannot claim "passed" no matter what
        # the other dimensions say.
        have_ux = ux_raw is not None and ux_raw > 0
        ux_ran = ux_raw is not None  # distinguishes "didn't run" vs "ran=0"
        is_fe_only = AcceptanceValidator._is_frontend_only_project(
            acceptance.get("per_requirement", {}),
        )
        # P1: document deliveries legitimately never run ux/api — the
        # per-requirement content review is the primary signal. Keyed
        # on artifact_type (not owner heuristics: document owners
        # aren't in the enum).
        # getattr guard: unit tests build bare validators via __new__
        # without a config attribute (measurement_invalid_test).
        is_doc_only = (
            (getattr(self, "config", None) or {}).get("artifact_type") or ""
        ) == "document"

        if is_doc_only:
            # The scoring LLM sometimes emits ux/api components even
            # though those phases never ran for a document artifact —
            # fabricated numbers. Neutralize them so the weighted
            # formulas, the api re-anchor and the ux pass-gate can't
            # act on hallucinations; content review is the only signal.
            have_ux = False
            has_api_score = False
            overall = req_avg
        elif not have_ux:
            # No usable UX score. Sub-cases:
            if is_fe_only and not ux_ran:
                # Pure frontend project + UX phase never ran (no backend
                # to validate, no Playwright result). Trust req_avg as
                # the primary signal — there's nothing else to gate on.
                if has_api_score:
                    overall = 0.5 * req_avg + 0.5 * api_score
                else:
                    overall = req_avg
            else:
                # Either UX ran and scored 0, OR project has backend/api
                # work that wasn't UX-validated. Cap at 0.70 to prevent
                # the pipeline claiming success without user-visible signal.
                if has_api_score:
                    overall = min(
                        0.5 * req_avg + 0.5 * api_score, 0.70,
                    )
                else:
                    overall = min(req_avg, 0.70)
        else:
            if has_api_score:
                overall = (
                    0.5 * ux_score
                    + 0.3 * api_score
                    + 0.2 * req_avg
                )
            else:
                overall = 0.6 * ux_score + 0.4 * req_avg

        # C: Anchor api_score to the real success rate observed during
        # the api-validation phase.  Previously this branch counted raw
        # 404/502/500/503 *substring* mentions in the report and, at
        # >=6, hard-capped api_score to 0.30 — a cliff that (a) gave no
        # convergence gradient (23 errors and 6 errors scored the same
        # 0.30, so a fix round that repaired 17 errors saw no movement)
        # and (b) miscounted narrative mentions like "fixed the 404".
        #
        # The api-validation phase already records deterministic call
        # stats (see _parse_api_validation_stats / self._last_api_validation_stats:
        # {"total": N, "errors_404_500": M}).  When present, derive
        # api_score = (total - err) / total so every repaired error
        # moves the score.  When stats are missing, fall back to the
        # regex mention count but fold it continuously (0.1 per mention)
        # instead of a single 0.30 cliff.
        # 来源: orchestration/_acceptance.py:889 _parse_api_validation_stats
        # 来源: orchestration/_acceptance.py:3553 self._last_api_validation_stats
        if has_api_score:
            _api_stats = getattr(self, "_last_api_validation_stats", None) or {}
            _stats_total = _api_stats.get("total", 0)
            _stats_err = _api_stats.get("errors_404_500", 0)
            if isinstance(_stats_total, int) and _stats_total > 0:
                # Deterministic call stats override the LLM's api_score in
                # BOTH directions.  min() alone only guarded against LLM
                # inflation; a subjective LLM 0 (e.g. "static site, not a
                # real API") would zero out a phase that measured 19/19
                # calls healthy (789 regression sample, 2026-07-20).
                _success_rate = (_stats_total - _stats_err) / _stats_total
                api_score = max(0.0, min(1.0, _success_rate))
                acceptance["api_success_rate"] = round(_success_rate, 4)
                acceptance["api_call_total"] = _stats_total
                acceptance["api_call_errors"] = _stats_err
            else:
                # Fallback: no deterministic stats — estimate error
                # volume from the report text and fold continuously.
                import re as _re_api
                _bad = len(_re_api.findall(
                    r"\b(?:404|502|500|503)\b", api_report or "",
                ))
                if _bad > 0:
                    api_score = min(api_score, max(0.0, 1.0 - _bad * 0.1))
                    acceptance["api_unreachable_count"] = _bad

            # P4: surface mechanical action-evidence verdicts for
            # observability (frontend delivery view / postmortems).
            _evidence_report = getattr(
                self, "_execution_evidence_report", None,
            )
            if _evidence_report:
                acceptance["execution_evidence"] = _evidence_report

            # Recompute overall with the anchored api_score.  Without
            # this, the api gradient never reaches the weighted total
            # (overall was computed above before the anchor) and the
            # fix round loses its convergence signal.  The D-block below
            # re-derives overall again when ux_blockers clamp ux_score.
            if have_ux:
                overall = (
                    0.5 * ux_score
                    + 0.3 * api_score
                    + 0.2 * req_avg
                )
            elif is_fe_only and not ux_ran:
                overall = 0.5 * req_avg + 0.5 * api_score
            else:
                overall = min(0.5 * req_avg + 0.5 * api_score, 0.70)

        # D: If the UX report surfaced blocking issues (blank page,
        # compile error, runtime crash, console errors, missing
        # functionality), cap ux_score and force the status down.
        # A user-visible failure is not something that can be averaged
        # away by a glowing code review.
        #
        # P0: consume the structured, evidence-anchored ux_verdict
        # (produced by _extract_ux_verdict / _anchor_ux_verdict before
        # this method runs).  Only a PRODUCT-kind blocking issue clamps
        # ux_score to 0.40; VALIDATOR-kind issues (chromium crashed,
        # Playwright/MCP timeout, DNS refused) are annotated but never
        # clamp — the delivery may be fine and the validator is the
        # broken thing (v106 T4a exemption, now independently wired
        # instead of the old elif that never fired when blockers hit).
        # When the verdict is unavailable (extraction failed), leave the
        # score untouched — a broken measurement is not a failed delivery.
        # 来源: orchestration/_acceptance.py _extract_ux_verdict
        _verdict = acceptance.get("ux_verdict") or {}
        _issues = _verdict.get("issues") if isinstance(_verdict, dict) else []
        if not isinstance(_issues, list):
            _issues = []
        _product_issues = [
            i for i in _issues
            if isinstance(i, dict)
            and str(i.get("kind", "")).lower() == "product"
        ]
        _validator_issues = [
            i for i in _issues
            if isinstance(i, dict)
            and str(i.get("kind", "")).lower() == "validator"
        ]
        _runtime_report_blockers: list[str] = []
        _runtime_scan_report = ux_report or ""
        _runtime_scan_report = re.sub(
            r"(?:不是|并非|没有(?:出现)?|未(?:出现|发现))\s*"
            r"(?:白屏|blank\s+page)",
            "",
            _runtime_scan_report,
            flags=re.IGNORECASE,
        )
        _runtime_scan_report = re.sub(
            r"(?:不是|并非|没有)\s*"
            r"(?:无可交互(?:问题|元素)?|no\s+interactive(?:\s+elements?)?)",
            "",
            _runtime_scan_report,
            flags=re.IGNORECASE,
        )
        if re.search(
            r"(?:Uncaught\s+)?(?:TypeError|ReferenceError)\s*:[^\n]{0,180}"
            r"(?:is not a function|Cannot read|undefined|null)",
            _runtime_scan_report,
            flags=re.IGNORECASE,
        ):
            _runtime_report_blockers.append(
                "UX report captured a product runtime exception",
            )
        if (
            re.search(
                r"白屏|blank\s+page",
                _runtime_scan_report,
                re.IGNORECASE,
            )
            and re.search(
                r"无可交互|no\s+interactive|zero\s+interactive",
                _runtime_scan_report,
                re.IGNORECASE,
            )
        ):
            _runtime_report_blockers.append(
                "UX report captured a blank page with no interaction",
            )

        def _issue_label(i: dict) -> str:
            return (
                f"{i.get('page', '')}: {i.get('symptom', '')}".strip(": ")
                or i.get("symptom", "")
                or i.get("page", "")
            )

        # ux_blockers stays a list so the passed-gate below (``not
        # ux_blockers``) keeps working unchanged.
        ux_blockers: list[str] = []
        if _verdict.get("blocking") and _product_issues:
            ux_blockers = [_issue_label(i) for i in _product_issues]
        if not ux_blockers and _runtime_report_blockers:
            ux_blockers = _runtime_report_blockers
            acceptance["ux_blocker_source"] = "runtime_report"
        if ux_blockers:
            ux_score = min(ux_score, 0.40)
            raw_score = acceptance.get("score")
            blocker_cap = 0.40
            if isinstance(raw_score, (int, float)):
                blocker_cap = min(blocker_cap, float(raw_score))
            # Recompute overall with the clamped ux_score
            if has_api_score and have_ux:
                overall = (
                    0.5 * ux_score
                    + 0.3 * api_score
                    + 0.2 * req_avg
                )
            elif have_ux:
                overall = 0.6 * ux_score + 0.4 * req_avg
            overall = min(overall, blocker_cap)
            acceptance["ux_blocking_issues"] = ux_blockers
        if _validator_issues:
            # Annotate (do not clamp) so downstream knows the UX score is
            # less reliable and a re-run may be warranted.
            acceptance["ux_validator_tool_errors"] = [
                _issue_label(i) for i in _validator_issues
            ]

        # Completion-ratio gate.  Without this, a round that ships
        # only half of its subtasks (e.g. frontend built, backend
        # untouched) can still claim "passed" because ux_score was
        # decent — but the backend routes are all 502 and the app is
        # actually unusable.  Reject "passed" unless at least 95% of
        # the planned subtasks actually finished.
        completion = acceptance.get("completion_ratio")
        if isinstance(completion, (int, float)) and completion < 0.95:
            if overall > 0.70:
                overall = min(overall, 0.70)
            acceptance["completion_gate_hit"] = True

        # API-error gate.  A delivery cannot claim "passed" while any
        # declared endpoint still returns 404/500 (deterministic stats
        # err>0) or remains status=claimed (unpublished_endpoints).
        # Previously api errors only bled through the weighted average
        # and could be masked by strong UX/req scores, so the passed
        # threshold was actually *looser* than the fix-round gradient.
        # Empty-contract / no-backend projects are unaffected: they have
        # no api-validation stats (total=0) and no claimed endpoints, so
        # api_errors_present stays False (see commit 2d23ce5c — api
        # contract seeding is skipped when no backend agent exists).
        # 来源: orchestration/_acceptance.py:1870 unpublished_endpoints
        # 来源: orchestration/_acceptance.py:3553 _last_api_validation_stats
        _gate_stats = getattr(self, "_last_api_validation_stats", None) or {}
        _gate_err = _gate_stats.get("errors_404_500", 0)
        _unpublished = acceptance.get("unpublished_endpoints") or []
        api_errors_present = (
            (isinstance(_gate_err, int) and _gate_err > 0)
            or bool(_unpublished)
        )

        # Determine status.  UX acts as a gate: even a high weighted
        # score cannot reach "passed" if the user-visible experience
        # is below 0.80 or has blocking issues.  Completion gate also
        # blocks "passed" if not enough subtasks actually finished.
        # API-error gate blocks "passed" when any declared endpoint is
        # still 404/500 or unpublished (highest reachable = partial).
        if (
            overall >= 0.90
            and (not have_ux or ux_score >= 0.80)
            and not ux_blockers
            and (completion is None or completion >= 0.95)
            and not api_errors_present
        ):
            status = "passed"
        elif overall >= 0.50:
            status = "partial"
        else:
            status = "failed"

        # P4 circuit-breaker: a requirement that demanded user
        # confirmation and got none is a hard block — a 98% score must
        # NOT ship an unconfirmed publish (round 800-2 regression).
        # Deterministic set computed from the gate audit log; also
        # force-fails those per_requirement entries so the fix round
        # receives them regardless of what the critic decided.
        _conf_unmet = getattr(self, "_confirmation_unmet", None) or []
        if _conf_unmet and status == "passed":
            status = "partial"
            acceptance["confirmation_blocked"] = list(_conf_unmet)
            per_req = acceptance.get("per_requirement")
            if isinstance(per_req, dict):
                for _rid in _conf_unmet:
                    entry = per_req.get(_rid)
                    if isinstance(entry, dict) and entry.get("passed"):
                        entry["passed"] = False
                        entry["score"] = 0
                        entry["reason"] = (
                            "需求要求先经用户确认，但本轮未发生任何用户"
                            "确认流程；请在修复轮调用 "
                            "mcp__user-gate__request_confirmation 工具向用户确认后再实施"
                        )
            logger.warning(
                "[confirmation-gate] blocking passed verdict: %s "
                "demanded user confirmation, none occurred",
                _conf_unmet,
            )

        old_score = acceptance.get("score", 0)
        acceptance["score"] = round(overall, 2)
        acceptance["status"] = status

        if abs(old_score - overall) > 0.02:
            logger.info(
                "Score recalculated: LLM=%.0f%% → deterministic=%.0f%% "
                "(req_avg=%.0f%%, api=%.0f%%, ux=%.0f%%)",
                old_score * 100, overall * 100,
                req_avg * 100, api_score * 100, ux_score * 100,
            )

    @staticmethod
    def _build_action_items(
        acceptance: dict[str, Any],
        ux_report: str = "",
        api_report: str = "",
        *,
        ownership_map: dict[str, str] | None = None,
        active_agents: list | None = None,
    ) -> None:
        """Partition fixes into owner-specific TODO lists.

        The fix round runs multiple agents in parallel.  If they all
        read the same "things are broken" summary they may race on the
        same issue from opposite sides (backend relaxes schema while
        frontend rewrites body — result: still broken).  This method
        scans the raw validation reports for concrete issues and
        assigns each to exactly one owner: ``backend``, ``frontend``,
        or ``shared_contract`` (a canonical contract decision that
        both sides must honour).

        **v108 T7:** Per-requirement failures are now routed through
        :func:`_route_action_item`.  If the requirement's affected
        files map to multiple agents, the item is marked
        ``collaborative: True`` + ``involved_agents: [...]`` and
        placed in a dedicated ``collaborative`` bucket rather than
        the legacy ``fullstack`` black hole.  Manager R2 synthesis
        then decomposes collaborative items into leader/follower
        sub-tasks with ``fine_dep`` ordering (see
        ``_MANAGER_R2_COLLABORATIVE_INSTRUCTION`` in
        ``container_orchestrator``).

        Args:
            acceptance: Acceptance result dict (mutated in place).
            ux_report: Raw UX validator text for regex scanning.
            api_report: Raw API validator text for regex scanning.
            ownership_map: Optional ``{file_path_or_prefix: agent_id}``
                map used to route per-requirement failures to
                specific agents.  When omitted, per-requirement items
                fall back to the legacy ``fullstack`` bucket so older
                call sites keep working (but without collaborative
                routing).
            active_agents: Optional list of agent ids / dicts used by
                the resolver's round-robin fallback.

        Writes ``acceptance['action_items']``.  Each entry:
            {"owner": "...", "type": "...", "detail": "...", "req": "..."}
        """
        import re
        items: list[dict[str, str]] = []
        text = f"{api_report}\n{ux_report}"

        # Missing routes → backend must add them.  404 responses in
        # the api-validation report are the strongest signal.
        for m in re.finditer(
            r"(4[0-9]{2})\s+(GET|POST|PUT|DELETE|PATCH)\s+"
            r"(/api/[^\s\"']+)",
            text,
        ):
            code, method, path = m.group(1), m.group(2), m.group(3)
            if code == "404":
                items.append({
                    "owner": "backend",
                    "type": "add_route",
                    "detail": f"{method} {path} missing — add route",
                    "req": "",
                })

        # v104 #1-C: contract align payload duplicated into
        # backend + frontend owners (plus a shared_contract
        # entry for human context).  Previously only
        # shared_contract was generated and that bucket was
        # ignored by the fix-round dispatcher, so these issues
        # never got addressed.
        for m in re.finditer(
            r"INVALID_PARAMS[^\n]*?(缺少必填字段|missing.*?field)[:：]?\s*"
            r"([^\n]+)",
            text, flags=re.IGNORECASE,
        ):
            field_desc = m.group(2).strip()[:120]
            # shared_contract: canonical record for logs/humans
            items.append({
                "owner": "shared_contract",
                "type": "align_payload",
                "detail": f"Payload field mismatch: {field_desc}",
                "req": "",
            })
            # backend side
            items.append({
                "owner": "backend",
                "type": "align_payload",
                "detail": (
                    f"Payload mismatch: {field_desc} — "
                    f"coordinate with frontend to accept or reject "
                    f"this field.  Do NOT wait for the other side; "
                    f"your side must declare which shape is correct."
                ),
                "req": "",
            })
            # frontend side
            items.append({
                "owner": "frontend",
                "type": "align_payload",
                "detail": (
                    f"Payload mismatch: {field_desc} — "
                    f"coordinate with backend to send the right "
                    f"shape.  Do NOT wait for the other side; "
                    f"your side must update the request body."
                ),
                "req": "",
            })

        # UX blocking issues → frontend unless explicitly server-side
        for blocker in acceptance.get("ux_blocking_issues", []) or []:
            items.append({
                "owner": "frontend",
                "type": "ux_blocker",
                "detail": f"UX validator reported: {blocker}",
                "req": "",
            })

        # Per-requirement failures → route to specific agent or mark
        # collaborative via _route_action_item (v108 T7).
        for rid, rdata in (
            acceptance.get("per_requirement", {}) or {}
        ).items():
            if not isinstance(rdata, dict):
                continue
            score = rdata.get("score", 1)
            if isinstance(score, (int, float)) and score < 0.5:
                reason = str(rdata.get("reason", ""))[:160]
                base = {
                    "owner": "fullstack",  # overridden below
                    "type": "requirement_fail",
                    "detail": f"{rid}: {reason}",
                    "req": rid,
                    "affected_files": list(
                        rdata.get("affected_files") or []
                    ),
                }
                # Include LLM-supplied owner enum (if any) so
                # _route_action_item can use tier-3 role fallback
                # when affected_files doesn't map cleanly.
                if isinstance(rdata.get("owner"), str):
                    base["owner_enum"] = rdata["owner"]

                if ownership_map is not None and active_agents:
                    # New path: route per-req via collaborative flag
                    route_input = {
                        "affected_files": base["affected_files"],
                        "owner": base.get("owner_enum"),
                    }
                    routed = _route_action_item(
                        route_input, ownership_map, active_agents,
                    )
                    merged = {**base, **{
                        k: v for k, v in routed.items()
                        if k in (
                            "owner_agent",
                            "collaborative",
                            "involved_agents",
                        )
                    }}
                    # Re-bucket: collaborative items go to their
                    # own bucket so fix-round dispatcher can surface
                    # them to Manager; single-owner items route into
                    # the agent's owner bucket when possible.
                    if merged.get("collaborative"):
                        merged["owner"] = "collaborative"
                    elif merged.get("owner_agent"):
                        merged["owner"] = merged["owner_agent"]
                    items.append(merged)
                else:
                    # Backward-compat: legacy fullstack bucket when
                    # caller didn't provide routing inputs.
                    items.append(base)

        # Group by owner for the fix round.  v108 T7 adds the
        # ``collaborative`` bucket for multi-owner items that Manager
        # must decompose into leader/follower sub-tasks.
        by_owner: dict[str, list[dict[str, str]]] = {
            "backend": [],
            "frontend": [],
            "shared_contract": [],
            "collaborative": [],
            "fullstack": [],
        }
        # Dedupe identical (owner, detail) pairs — easy to accumulate
        # duplicates across UX + API + per_req scans.
        seen: set[tuple[str, str]] = set()
        for it in items:
            key = (it["owner"], it["detail"])
            if key in seen:
                continue
            seen.add(key)
            # v103 #4: attach affected_files for precise revert.
            # Only overwrite when not already populated by T7 routing
            # (requirement_fail items already carry structured files
            # from per_requirement.affected_files).
            if not it.get("affected_files"):
                it["affected_files"] = _extract_affected_files(
                    it.get("detail", ""),
                )
            by_owner.setdefault(it["owner"], []).append(it)

        acceptance["action_items"] = by_owner
        total = sum(len(v) for v in by_owner.values())
        if total:
            logger.info(
                "Action items generated: %d total "
                "(backend=%d frontend=%d contract=%d "
                "collaborative=%d fullstack=%d)",
                total,
                len(by_owner["backend"]),
                len(by_owner["frontend"]),
                len(by_owner["shared_contract"]),
                len(by_owner["collaborative"]),
                len(by_owner["fullstack"]),
            )

    def _post_process_per_requirement(
        self, acceptance: dict[str, Any],
    ) -> None:
        """Normalise per-requirement scores and build targeted feedback.

        Feedback items for requirements that passed in the previous
        round but fail now (regressions, see :func:`_mark_regressions`)
        are prefixed with a regression warning and moved to the front of
        the feedback list so the rework agent triages them first.

        Args:
            acceptance (`dict[str, Any]`):
                Acceptance result dict, mutated in place
                (``per_requirement`` scores, ``recommendations``,
                ``regressed_req_ids``).
        """
        per_req = acceptance.get("per_requirement", {})
        if not per_req:
            return

        for rid, rdata in per_req.items():
            if isinstance(rdata, dict):
                s = rdata.get("score", 0)
                if isinstance(s, (int, float)) and s > 1:
                    rdata["score"] = s / 100.0

        regressed = _mark_regressions(
            getattr(self, "_prev_per_requirement", None), per_req,
        )
        if regressed:
            acceptance["regressed_req_ids"] = sorted(regressed)

        failed_pairs = [
            (str(rid), f"[{rid}] {rdata.get('reason', 'failed')}")
            for rid, rdata in per_req.items()
            if isinstance(rdata, dict)
            and not rdata.get("passed", True)
        ]
        failed_reqs = _prioritize_regression_feedback(
            failed_pairs, regressed,
        )
        if failed_reqs:
            existing_recs = acceptance.get("recommendations", [])
            # Shape defense: scoring LLM occasionally returns
            # recommendations as a bare string (same family as the
            # chunk-result-not-a-list crash).
            if isinstance(existing_recs, str):
                existing_recs = (
                    [existing_recs] if existing_recs.strip() else []
                )
            elif not isinstance(existing_recs, list):
                existing_recs = []
            acceptance["recommendations"] = (
                failed_reqs + existing_recs
            )

    @staticmethod
    def _extract_text_from_stream_json(raw: str) -> str:
        """Extract assistant text from stream-json output."""
        texts: list[str] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                texts.append(line)
                continue

            msg_type = obj.get("type", "")
            if msg_type == "assistant":
                msg = obj.get("message", {})
                content = msg.get("content", "")
                if isinstance(content, str):
                    texts.append(content)
                elif isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict):
                            texts.append(block.get("text", ""))
                        elif isinstance(block, str):
                            texts.append(block)
            elif msg_type == "result":
                result_text = obj.get("result", "")
                if isinstance(result_text, str):
                    texts.append(result_text)

        return "\n".join(texts)


def _validate_contract_drift(
    spec_path: str,
    frontend_dir: str,
) -> set:
    """v116-2b: Language-agnostic API contract drift detector.

    Extracts declared API paths from OpenAPI spec (yaml/json), scans
    frontend source for fetch/axios/api URLs, returns the set of URLs
    called by frontend but NOT declared in spec (= drift).

    Args:
        spec_path (`str`):
            Path to shared/contracts/api_spec.yaml or .json
        frontend_dir (`str`):
            Root of frontend source to scan

    Returns:
        `set`:
            Set of URLs called but not declared (drift set). Empty = no drift.
    """
    import os
    import re
    if not os.path.exists(spec_path) or not os.path.isdir(frontend_dir):
        return set()
    # Parse declared paths (OpenAPI YAML/JSON, simple regex-based)
    declared: set = set()
    try:
        with open(spec_path, encoding="utf-8") as f:
            text = f.read()
        # Match indented path keys under "paths:" (2 or 4 space indent)
        for m in re.finditer(
            r"^\s{2,6}(/[^:\s]+):\s*(\{|#|$)",
            text,
            flags=re.MULTILINE,
        ):
            declared.add(m.group(1))
    except Exception:
        return set()
    if not declared:
        return set()
    # Scan frontend source for fetch/axios URL references
    url_regexes = [
        re.compile(r"""fetch\s*\(\s*['"`](/api/[^'"`?\s]+)"""),
        re.compile(r"""axios\s*\.\s*\w+\(\s*['"`](/api/[^'"`?\s]+)"""),
        re.compile(r"""api\s*\.\s*\w+\(\s*['"`](/api/[^'"`?\s]+)"""),
    ]
    called: set = set()
    skip_dirs = ("node_modules", ".git", "dist", "build", "generated", ".next")
    for root, _, files in os.walk(frontend_dir):
        if any(sd in root.split(os.sep) for sd in skip_dirs):
            continue
        for fn in files:
            if not fn.endswith(
                (".ts", ".tsx", ".js", ".jsx", ".vue", ".svelte", ".mjs")
            ):
                continue
            try:
                with open(os.path.join(root, fn), encoding="utf-8") as f:
                    content = f.read()
            except Exception:
                continue
            for rx in url_regexes:
                for m in rx.finditer(content):
                    url = m.group(1)
                    # Normalize (strip trailing punctuation)
                    url = url.split("?")[0].split("#")[0].rstrip("/")
                    if url.startswith("/api"):
                        called.add(url)
    # Diff: called - declared (with path-param wildcard match)
    drift: set = set()
    for url in called:
        matched = False
        for dec in declared:
            if url == dec or url == dec.rstrip("/"):
                matched = True
                break
            # OpenAPI-style {param} → regex [^/]+
            dec_pat = re.sub(r"\{[^}]+\}", r"[^/]+", dec.rstrip("/"))
            if re.fullmatch(dec_pat, url):
                matched = True
                break
        if not matched:
            drift.add(url)
    return drift
