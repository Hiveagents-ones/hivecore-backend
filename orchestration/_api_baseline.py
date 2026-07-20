"""API baseline capture + deterministic replay for fix rounds.

Layer ④ of the defect-driven fix round.  After the api-validation phase
produces a text report, the successful idempotent (``GET``) calls are
persisted as a baseline.  After a fix round delivers code but *before*
acceptance re-scores, the baseline is replayed with plain ``urllib`` (no
LLM): an endpoint that returned ``2xx`` last round but now returns
``404`` / ``500`` / refuses the connection is a mechanical regression.

The replay is intentionally conservative:

* only ``GET`` requests are captured/replayed (idempotent — replaying
  a ``POST`` could mutate state);
* if *every* replayed request fails to connect the service is treated
  as ``service_down`` rather than as a wall of regressions (the fix
  round may simply not have restarted the service yet);
* a missing baseline (first round) is a silent skip;
* each request is capped at ``per_request_timeout`` seconds and the
  whole replay at ``total_timeout`` seconds.
"""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

DEFAULT_BASELINE_PATH = "/workspace/shared/api_baseline.json"

# Patterns matching an api-validation report line that carries a full
# ``METHOD URL → STATUS`` triple.  Kept deliberately narrow (needs the
# arrow *and* a 3-digit status) so prose mentioning "GET" doesn't leak
# into the baseline.
_ENDPOINT_PATTERNS = [
    re.compile(
        r"(?:API:\s*)?\b(GET)\b\s+(\S+)\s*(?:→|->|=>)\s*\[?(\d{3})\]?",
    ),
]


@dataclass
class ApiRegression:
    """A single endpoint that regressed between rounds.

    Attributes:
        url (`str`):
            The (possibly relativized) endpoint URL.
        method (`str`):
            HTTP method — always ``GET`` for replayable baselines.
        prev_status (`int`):
            Status recorded in the baseline (a ``2xx`` / ``3xx``).
        new_status (`int`):
            Status observed on replay; ``0`` means connection failure.
    """

    url: str
    method: str
    prev_status: int
    new_status: int

    def as_dict(self) -> dict:
        """Return a JSON-serializable representation.

        Returns:
            `dict`:
                Mapping with ``endpoint``, ``method``, ``prev_status``
                and ``new_status`` keys.
        """
        return {
            "endpoint": self.url,
            "method": self.method,
            "prev_status": self.prev_status,
            "new_status": self.new_status,
        }


@dataclass
class ReplayResult:
    """Outcome of replaying an API baseline.

    Attributes:
        regressions (`list[ApiRegression]`):
            Endpoints that went from success to failure.
        service_down (`bool`):
            ``True`` when *every* replayed endpoint failed to connect —
            treated as "service not up yet", not as regressions.
        skipped (`bool`):
            ``True`` when there was no baseline to replay.
        checked (`int`):
            Number of endpoints actually replayed.
    """

    regressions: list[ApiRegression] = field(default_factory=list)
    service_down: bool = False
    skipped: bool = False
    checked: int = 0

    def feedback_lines(self) -> list[str]:
        """Render regressions as human-readable feedback strings.

        Returns:
            `list[str]`:
                One line per regression, empty when there are none.
        """
        lines: list[str] = []
        for reg in self.regressions:
            new = (
                "连接失败" if reg.new_status == 0
                else str(reg.new_status)
            )
            lines.append(
                f"[API 回归] {reg.method} {reg.url}: "
                f"上轮 {reg.prev_status} → 本轮 {new}"
                "（fix 轮打坏了上轮健康的接口，必须还原）"
            )
        return lines

    def fatal_files(self) -> list[str]:
        """Return synthetic fatal-file markers for selective revert.

        The orchestrator's selective-revert path keys off ``fatal_files``.
        API regressions have no single owning file, so we emit stable
        pseudo-paths that flag the round as regressed without pointing at
        a real file (the diff-scope guard handles real files).

        Returns:
            `list[str]`:
                Pseudo path markers, one per regressed endpoint.
        """
        return [
            f"__api_regression__/{reg.method}{reg.url}"
            for reg in self.regressions
        ]


def parse_get_endpoints(api_report: str) -> list[dict]:
    """Extract successful ``GET`` endpoints from an api-validation report.

    Only ``GET`` requests whose reported status is ``2xx`` or ``3xx`` are
    returned, since those are the ones safe to replay idempotently.

    Args:
        api_report (`str`):
            Raw text output of the api-validation phase.

    Returns:
        `list[dict]`:
            List of ``{"method", "url", "expected_status"}`` dicts,
            de-duplicated by ``(method, url)``.
    """
    if not api_report:
        return []
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for pat in _ENDPOINT_PATTERNS:
        for m in pat.finditer(api_report):
            method = m.group(1).upper()
            url = m.group(2).strip().strip("`\"'")
            try:
                status = int(m.group(3))
            except ValueError:
                continue
            if not (200 <= status < 400):
                continue
            key = (method, url)
            if key in seen:
                continue
            seen.add(key)
            out.append(
                {
                    "method": method,
                    "url": url,
                    "expected_status": status,
                },
            )
    return out


def _get_endpoints_from_structured(entries: list[dict]) -> list[dict]:
    """Extract replayable ``GET`` endpoints from structured api results.

    Structured entries (from the forced-tool_use extractor) carry
    ``method`` / ``url`` / ``status``.  Only ``GET`` calls whose observed
    status is ``2xx`` / ``3xx`` are kept (idempotent + healthy).

    Args:
        entries (`list[dict]`):
            ``{"method", "url", "status", ...}`` dicts.

    Returns:
        `list[dict]`:
            De-duplicated ``{"method", "url", "expected_status"}`` dicts.
    """
    seen: set[tuple[str, str]] = set()
    out: list[dict] = []
    for ep in entries or []:
        if not isinstance(ep, dict):
            continue
        if str(ep.get("method", "")).upper() != "GET":
            continue
        url = str(ep.get("url") or "").strip().strip("`\"'")
        if not url:
            continue
        try:
            status = int(ep.get("status"))
        except (TypeError, ValueError):
            continue
        if not (200 <= status < 400):
            continue
        key = ("GET", url)
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {"method": "GET", "url": url, "expected_status": status},
        )
    return out


def parse_spec_get_endpoints(spec_path: str) -> list[dict]:
    """Derive baseline ``GET`` endpoints from an api_spec.json contract.

    Fallback source (问题8) when the api-validation report yielded no
    endpoints: the contract's declared ``GET`` paths are healthy-by-intent
    and worth replaying.  Supports the project's flat shape
    (``{"paths": {path: {"method": "GET", ...}}}``, method defaulting to
    ``GET`` when absent) and the OpenAPI shape
    (``{"paths": {path: {"get": {...}}}}``).

    Args:
        spec_path (`str`):
            Path to ``api_spec.json``.

    Returns:
        `list[dict]`:
            De-duplicated ``{"method", "url", "expected_status"}`` dicts
            (``expected_status`` defaults to ``200``).
    """
    if not spec_path:
        return []
    try:
        with open(spec_path, encoding="utf-8") as fh:
            spec = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return []
    paths = spec.get("paths") if isinstance(spec, dict) else None
    if not isinstance(paths, dict):
        return []
    seen: set[str] = set()
    out: list[dict] = []
    for path, meta in paths.items():
        if not isinstance(path, str) or not path:
            continue
        if not isinstance(meta, dict):
            continue
        _verbs = {"get", "post", "put", "delete", "patch", "head", "options"}
        _verb_keys = {k.lower() for k in meta} & _verbs
        if _verb_keys:
            # OpenAPI shape: include only when a "get" operation exists.
            is_get = "get" in _verb_keys
        else:
            # Flat shape: explicit method field, defaulting to GET.
            is_get = str(meta.get("method", "GET")).upper() == "GET"
        if not is_get:
            continue
        if path in seen:
            continue
        seen.add(path)
        out.append(
            {"method": "GET", "url": path, "expected_status": 200},
        )
    return out


def _relative_path(url: str) -> str:
    """Reduce a URL to its path (+query) for base-url-agnostic replay.

    Args:
        url (`str`):
            Absolute or relative URL.

    Returns:
        `str`:
            The path component, or the original string when it is
            already relative.
    """
    m = re.match(r"^https?://[^/]+(/.*)$", url)
    if m:
        return m.group(1)
    return url if url.startswith("/") else "/" + url


def write_baseline(
    api_report: str,
    base_url: str = "",
    path: str = DEFAULT_BASELINE_PATH,
    structured_endpoints: list[dict] | None = None,
    fallback_spec_path: str | None = None,
) -> list[dict]:
    """Persist successful ``GET`` endpoints as a replay baseline.

    Source priority (问题8 — avoid an empty baseline that makes replay a
    no-op):
      1. ``GET`` triples parsed from the report text;
      2. structured api-results endpoints (forced tool_use);
      3. the contract's declared ``GET`` paths (``fallback_spec_path``).

    Args:
        api_report (`str`):
            Raw api-validation report text.
        base_url (`str`, optional):
            Base URL the endpoints were reached at (stored for
            reference; replay may override it).
        path (`str`, optional):
            Destination JSON file path.
        structured_endpoints (`list[dict] | None`, optional):
            Structured ``{"method", "url", "status"}`` results from the
            forced tool_use extractor.
        fallback_spec_path (`str | None`, optional):
            Path to ``api_spec.json`` used to seed the baseline from
            declared ``GET`` paths when nothing else is available.

    Returns:
        `list[dict]`:
            The endpoint list that was written (possibly empty).
    """
    endpoints = parse_get_endpoints(api_report)
    source = "report_text"
    if not endpoints and structured_endpoints:
        endpoints = _get_endpoints_from_structured(structured_endpoints)
        if endpoints:
            source = "structured_tool_use"
    if not endpoints and fallback_spec_path:
        endpoints = parse_spec_get_endpoints(fallback_spec_path)
        if endpoints:
            source = "api_spec_fallback"
    payload = {
        "base_url": base_url or "",
        "captured_at": time.time(),
        "endpoints": endpoints,
        "source": source,
    }
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
    except OSError as exc:
        logger.warning("[api-baseline] write failed: %s", exc)
        return endpoints
    logger.info(
        "[api-baseline] wrote %d GET endpoints to %s (source=%s)",
        len(endpoints), path, source,
    )
    return endpoints


def _probe(url: str, timeout: float) -> int:
    """Issue a ``GET`` and return the HTTP status, ``0`` on connect fail.

    Args:
        url (`str`):
            Absolute URL to fetch.
        timeout (`float`):
            Per-request timeout in seconds.

    Returns:
        `int`:
            HTTP status code, or ``0`` when the connection could not be
            established / timed out.
    """
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0


def replay_baseline(
    base_url: str,
    path: str = DEFAULT_BASELINE_PATH,
    per_request_timeout: float = 5.0,
    total_timeout: float = 60.0,
    _probe_fn=_probe,
) -> ReplayResult:
    """Replay a stored baseline and detect regressions.

    Args:
        base_url (`str`):
            Base URL to replay against (overrides the stored one so a
            changed service port is honoured).
        path (`str`, optional):
            Baseline JSON path.
        per_request_timeout (`float`, optional):
            Per-request timeout in seconds.
        total_timeout (`float`, optional):
            Overall replay budget in seconds.
        _probe_fn (callable, optional):
            Injection point for tests; defaults to a real ``urllib``
            probe. Signature ``(url: str, timeout: float) -> int``.

    Returns:
        `ReplayResult`:
            Structured outcome (regressions / service_down / skipped).
    """
    try:
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return ReplayResult(skipped=True)

    endpoints = payload.get("endpoints", []) or []
    if not endpoints:
        return ReplayResult(skipped=True)

    base = (base_url or payload.get("base_url") or "").rstrip("/")
    started = time.monotonic()
    regressions: list[ApiRegression] = []
    connect_failures = 0
    checked = 0

    for ep in endpoints:
        if time.monotonic() - started > total_timeout:
            logger.warning("[api-baseline] replay hit total timeout")
            break
        method = str(ep.get("method", "GET")).upper()
        if method != "GET":
            continue
        rel = _relative_path(str(ep.get("url", "")))
        prev = int(ep.get("expected_status", 0) or 0)
        full = base + rel if base else rel
        status = _probe_fn(full, per_request_timeout)
        checked += 1
        if status == 0:
            connect_failures += 1
            regressions.append(
                ApiRegression(rel, method, prev, 0),
            )
        elif status >= 400:
            regressions.append(
                ApiRegression(rel, method, prev, status),
            )

    # Every single call failed to connect → service simply isn't up.
    if checked > 0 and connect_failures == checked:
        logger.warning(
            "[api-baseline] all %d replays failed to connect — "
            "treating as service_down, not regression", checked,
        )
        return ReplayResult(service_down=True, checked=checked)

    return ReplayResult(
        regressions=regressions, checked=checked,
    )
