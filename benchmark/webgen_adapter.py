"""WebGen-Bench generation adapter for HiveCore.

This module drives HiveCore through one full "natural-language instruction ->
build a complete web project -> capture codebase + live preview URL" loop for
every instruction in the WebGen-Bench test set (101 instructions / 647 test
cases, MIT licensed dataset ``luzimu/WebGen-Bench``).

It mirrors the generation-script pattern used by the official Bolt.diy /
OpenHands / Aider forks (WebGen-Bench has no clean adapter API; each framework
ships its own generation script). The produced ``outputs/<arm>/<id>/`` layout is
meant to be consumed by the official evaluation harness
(``src/ui_test_bolt`` WebVoyager functional test + ``src/grade_appearance_bolt_diy``
GPT-4o appearance scoring).

Differentiation experiment (the real value of running this benchmark): run three
arms on the same instruction set and compare the official functional-success
rate ::

    arm=multi_agent   HiveCore full orchestration (the claim)
    arm=single_agent  HiveCore with parallel orchestration disabled (ablation)
    (external)        OpenHands / Bolt.diy official baselines (SOTA 27.8%)

The first two arms isolate the orchestration contribution from the underlying
model; the third anchors against published single-agent frameworks.

Every HiveCore endpoint used below was verified against the live source tree;
provenance is cited inline as ``# src: <path>:<line>``.

Usage::

    python -m benchmark.webgen_adapter \
        --base-url https://testapi.yisuitec.com \
        --api-key  hc_xxxxxxxx \
        --dataset  data/webgen_test.jsonl \
        --arm      multi_agent \
        --out      outputs \
        --limit    2          # smoke: drive only the first 2 instructions

The dataset file is the WebGen-Bench test split exported to JSON Lines with the
original fields (``id``, ``instruction``, ``application_type``, ``ui_instruct``).
Export once with::

    python -c "from datasets import load_dataset; \
        load_dataset('luzimu/WebGen-Bench', split='test') \
        .to_json('data/webgen_test.jsonl')"
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Iterator


# Terminal ExecutionRound states.
# src: execution/models.py:34 (status field) + :156-176 (start/complete/fail/cancel)
_TERMINAL_STATES = {"completed", "failed", "cancelled"}


def _http_json(
    method: str,
    url: str,
    api_key: str,
    body: dict[str, Any] | None = None,
    timeout: float = 60.0,
) -> tuple[int, Any]:
    """Issue a JSON HTTP request using only the standard library.

    Authentication uses the ``X-API-Key`` tenant header.

    Args:
        method (`str`):
            HTTP verb, e.g. ``"GET"`` or ``"POST"``.
        url (`str`):
            Fully-qualified request URL.
        api_key (`str`):
            Tenant API key sent as ``X-API-Key``.
            src: observability/views.py:36 (IsAuthenticatedOrAPIKey); the tenant
            is resolved from this header by tenant middleware.
        body (`dict[str, Any] | None`, optional):
            JSON request body for write methods.
        timeout (`float`, optional):
            Socket timeout in seconds.

    Returns:
        `tuple[int, Any]`:
            HTTP status code and the parsed JSON response (or raw text on
            non-JSON responses).
    """
    import urllib.error
    import urllib.request

    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url=url, data=data, method=method)
    req.add_header("X-API-Key", api_key)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        status = exc.code
    try:
        return status, json.loads(raw)
    except json.JSONDecodeError:
        return status, raw


class HiveCoreClient:
    """Thin HTTP client over the HiveCore execution API.

    All endpoints are the production/staging REST surface, identical to what the
    frontend uses, so the benchmark exercises the real sanctioned path.
    """

    def __init__(self, base_url: str, api_key: str, timeout: float = 60.0) -> None:
        """Initialise the client.

        Args:
            base_url (`str`):
                API root, e.g. ``https://testapi.yisuitec.com`` (no trailing slash).
            api_key (`str`):
                Tenant API key.
            timeout (`float`, optional):
                Per-request socket timeout in seconds.
        """
        self._base = base_url.rstrip("/")
        self._key = api_key
        self._timeout = timeout

    def create_project(self, name: str, artifact_type: str = "web") -> int:
        """Create a fresh project and return its integer id.

        One project hosts at most one active execution round
        (src: execution/views.py:557-562, BusinessError 4070003), so the caller
        creates one project per benchmark instruction.

        Args:
            name (`str`):
                Human-readable project name.
            artifact_type (`str`, optional):
                Expected artifact type; ``"web"`` for WebGen-Bench.

        Returns:
            `int`:
                The new project id.
        """
        # POST /api/v1/projects/  src: api/urls.py:37 (ProjectViewSetExtended)
        # Writable fields incl. name/description/artifact_type; tenant is set
        # server-side from the API key. src: api/serializers.py:258-287,
        # api/views.py:195 (perform_create -> request.tenant).
        status, resp = _http_json(
            "POST",
            f"{self._base}/api/v1/projects/",
            self._key,
            {"name": name, "artifact_type": artifact_type},
            self._timeout,
        )
        if status not in (200, 201):
            raise RuntimeError(f"create_project failed [{status}]: {resp}")
        return int(resp["id"])

    def start_execution(self, project_id: int, requirement: str, parallel: bool) -> str:
        """Start an execution round and return its uuid.

        Args:
            project_id (`int`):
                Target project id.
            requirement (`str`):
                Natural-language requirement (the WebGen-Bench instruction).
            parallel (`bool`):
                Whether orchestration runs tasks in parallel. ``False`` is the
                closest API-level lever for the single-agent ablation arm.

        Returns:
            `str`:
                The ExecutionRound uuid.
        """
        # POST /api/v1/projects/<id>/execute/  src: backend/urls.py:73
        # Body fields src: execution/serializers.py:189-197 (ExecutionStartSerializer).
        status, resp = _http_json(
            "POST",
            f"{self._base}/api/v1/projects/{project_id}/execute/",
            self._key,
            {"requirement": requirement, "parallel": parallel, "max_rounds": 99},
            self._timeout,
        )
        if status not in (200, 201):
            raise RuntimeError(f"start_execution failed [{status}]: {resp}")
        # Response carries the created ExecutionRound; id is its uuid pk.
        round_id = resp.get("id") or resp.get("execution_round_id")
        if not round_id:
            raise RuntimeError(f"start_execution: no round id in response: {resp}")
        return str(round_id)

    def get_round_status(self, round_id: str) -> str:
        """Return the current status string for an execution round.

        Args:
            round_id (`str`):
                ExecutionRound uuid.

        Returns:
            `str`:
                Status value (e.g. ``pending`` / ``running`` / ``completed`` /
                ``failed`` / ``cancelled``). src: execution/models.py:17-34.
        """
        # GET /api/v1/execution/rounds/<uuid>/  src: execution/urls.py:32
        status, resp = _http_json(
            "GET",
            f"{self._base}/api/v1/execution/rounds/{round_id}/",
            self._key,
            None,
            self._timeout,
        )
        if status != 200:
            raise RuntimeError(f"get_round_status failed [{status}]: {resp}")
        return str(resp.get("status", "unknown"))

    def get_preview_url(self, round_id: str) -> str:
        """Return the live preview URL for a round, or empty string if not ready.

        The URL is only populated while the preview session is ``running`` and
        stays live for ~24h (src: execution/models.py:877 preview_url property;
        PreviewSession expiry default 24h). WebVoyager must hit it within that
        window.

        Args:
            round_id (`str`):
                ExecutionRound uuid.

        Returns:
            `str`:
                Wildcard subdomain URL such as
                ``https://p<prefix>.ones.yisuitec.com/`` or ``""``.
        """
        # GET /api/v1/execution/rounds/<uuid>/preview/  src: execution/urls.py:54
        status, resp = _http_json(
            "GET",
            f"{self._base}/api/v1/execution/rounds/{round_id}/preview/",
            self._key,
            None,
            self._timeout,
        )
        if status != 200 or not isinstance(resp, dict):
            return ""
        return str(resp.get("preview_url", "") or "")

    def list_artifacts(self, round_id: str) -> list[dict[str, Any]]:
        """List code artifacts produced by a round.

        Args:
            round_id (`str`):
                ExecutionRound uuid.

        Returns:
            `list[dict[str, Any]]`:
                Artifact summaries with ``id`` / ``file_path`` / ``download_url``
                / ``storage_type``. src: execution/serializers.py:299-327.
        """
        # GET /api/v1/execution/artifacts/?execution_round=<uuid>
        # src: execution/urls.py:33 (ExecutionArtifactViewSet)
        status, resp = _http_json(
            "GET",
            f"{self._base}/api/v1/execution/artifacts/?execution_round={round_id}",
            self._key,
            None,
            self._timeout,
        )
        if status != 200:
            raise RuntimeError(f"list_artifacts failed [{status}]: {resp}")
        return resp.get("results", resp) if isinstance(resp, dict) else resp

    def get_artifact_content(self, artifact_id: str) -> str:
        """Fetch the textual content of a single artifact.

        Args:
            artifact_id (`str`):
                Artifact id.

        Returns:
            `str`:
                File content (empty for externally-stored binaries; use the
                artifact's ``download_url`` in that case).
                src: execution/serializers.py:331-360 (detail incl. ``content``).
        """
        status, resp = _http_json(
            "GET",
            f"{self._base}/api/v1/execution/artifacts/{artifact_id}/",
            self._key,
            None,
            self._timeout,
        )
        if status != 200:
            raise RuntimeError(f"get_artifact_content failed [{status}]: {resp}")
        return str(resp.get("content", "") or "")


def load_instructions(dataset_path: str) -> Iterator[dict[str, Any]]:
    """Yield WebGen-Bench test instructions from a JSON Lines file.

    Args:
        dataset_path (`str`):
            Path to the exported test split (one JSON object per line with the
            original ``id`` / ``instruction`` / ``application_type`` /
            ``ui_instruct`` fields).

    Yields:
        `dict[str, Any]`:
            One instruction record.
    """
    with open(dataset_path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                yield json.loads(line)


def run_instruction(
    client: HiveCoreClient,
    record: dict[str, Any],
    arm: str,
    out_dir: Path,
    poll_interval: float,
    deadline_s: float,
) -> dict[str, Any]:
    """Drive HiveCore for a single instruction and persist the result.

    Args:
        client (`HiveCoreClient`):
            Configured API client.
        record (`dict[str, Any]`):
            One WebGen-Bench instruction record.
        arm (`str`):
            Experiment arm: ``"multi_agent"`` or ``"single_agent"``.
        out_dir (`Path`):
            Root output directory; files land under ``out_dir/arm/<id>/``.
        poll_interval (`float`):
            Seconds between status polls.
        deadline_s (`float`):
            Max seconds to wait for a terminal status before giving up.

    Returns:
        `dict[str, Any]`:
            Summary row (id, status, preview_url, round_id, artifact count, elapsed).
    """
    inst_id = str(record["id"])
    instruction = record["instruction"]
    target = out_dir / arm / inst_id
    target.mkdir(parents=True, exist_ok=True)

    parallel = arm == "multi_agent"
    started = time.monotonic()
    project_id = client.create_project(name=f"webgen-{arm}-{inst_id}")
    round_id = client.start_execution(project_id, instruction, parallel=parallel)

    status = "pending"
    while time.monotonic() - started < deadline_s:
        status = client.get_round_status(round_id)
        if status in _TERMINAL_STATES:
            break
        time.sleep(poll_interval)

    preview_url = client.get_preview_url(round_id) if status == "completed" else ""
    artifacts = client.list_artifacts(round_id) if status == "completed" else []

    # Materialise the generated codebase so the official harness can build/serve it.
    code_root = target / "codebase"
    written = 0
    for art in artifacts:
        rel = art.get("file_path")
        if not rel:
            continue
        dest = code_root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        content = client.get_artifact_content(str(art["id"]))
        dest.write_text(content, encoding="utf-8")
        written += 1

    summary = {
        "id": inst_id,
        "arm": arm,
        "application_type": record.get("application_type"),
        "ui_instruct": record.get("ui_instruct"),  # test cases for WebVoyager
        "project_id": project_id,
        "round_id": round_id,
        "status": status,
        "preview_url": preview_url,
        "artifact_count": written,
        "elapsed_s": round(time.monotonic() - started, 1),
    }
    (target / "meta.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8",
    )
    return summary


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for the WebGen-Bench generation pass.

    Args:
        argv (`list[str] | None`, optional):
            Argument vector (defaults to ``sys.argv``).

    Returns:
        `int`:
            Process exit code (0 on success).
    """
    parser = argparse.ArgumentParser(description="WebGen-Bench generation adapter for HiveCore")
    parser.add_argument("--base-url", required=True, help="API root, e.g. https://testapi.yisuitec.com")
    parser.add_argument("--api-key", required=True, help="Tenant API key (X-API-Key)")
    parser.add_argument("--dataset", required=True, help="Path to webgen test split (.jsonl)")
    parser.add_argument("--arm", choices=["multi_agent", "single_agent"], default="multi_agent")
    parser.add_argument("--out", default="outputs", help="Output root directory")
    parser.add_argument("--limit", type=int, default=0, help="Only run the first N instructions (0 = all)")
    parser.add_argument("--poll-interval", type=float, default=30.0, help="Seconds between status polls")
    parser.add_argument("--deadline", type=float, default=7200.0, help="Per-instruction timeout (seconds)")
    args = parser.parse_args(argv)

    client = HiveCoreClient(args.base_url, args.api_key)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    results_path = out_dir / args.arm / "results.jsonl"
    results_path.parent.mkdir(parents=True, exist_ok=True)

    records = list(load_instructions(args.dataset))
    if args.limit > 0:
        records = records[: args.limit]

    print(f"[webgen] arm={args.arm} instructions={len(records)} -> {out_dir}")
    with open(results_path, "w", encoding="utf-8") as out_fh:
        for i, record in enumerate(records, 1):
            try:
                summary = run_instruction(
                    client, record, args.arm, out_dir, args.poll_interval, args.deadline,
                )
            except Exception as exc:  # keep the batch alive; record the failure
                summary = {"id": str(record.get("id")), "arm": args.arm, "status": "error", "error": str(exc)}
            out_fh.write(json.dumps(summary, ensure_ascii=False) + "\n")
            out_fh.flush()
            print(f"[webgen] {i}/{len(records)} id={summary['id']} "
                  f"status={summary['status']} preview={summary.get('preview_url', '')}")

    print(f"[webgen] done -> {results_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
