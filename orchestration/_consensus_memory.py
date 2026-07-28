# -*- coding: utf-8 -*-
"""Cross-round consensus decision persistence (domain-agnostic).

A fresh execution round re-runs the Manager-guided roundtable from
scratch, so architecture decisions (repos / frameworks / ports) taken in
an earlier round are forgotten and can silently drift between rounds
(e.g. round N picks Express on port 8000, round N+1 re-selects FastAPI on
uvicorn for the *same* project).

This module persists the consensus **product** as an opaque JSON blob
keyed by ``(tenant, project)`` and loads it back on the next round so the
roundtable can be downgraded to "confirm + increment" instead of
re-negotiating settled decisions.  It intentionally stores and returns
the blob verbatim — no framework/language/port awareness lives here; all
domain knowledge stays in the role templates and the orchestrator.
"""
from __future__ import annotations

import copy
import json
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

_KEY_TEMPLATE = "consensus/{tenant}/{project}/decisions.json"
_RUNTIME_OWNER_FIELDS = {
    "agents",
    "scaffold_agent",
    "initializer_agent",
    "service_runners",
}


def _strip_runtime_ownership(
    project_spec: dict[str, Any],
    services: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Remove per-execution agent IDs before architecture persistence."""
    stable_spec = copy.deepcopy(project_spec)
    for repo in stable_spec.get("repos", []) or []:
        if isinstance(repo, dict):
            for field in _RUNTIME_OWNER_FIELDS:
                repo.pop(field, None)

    stable_services = copy.deepcopy(services)
    if isinstance(stable_services, dict):
        for service in (stable_services.get("services") or {}).values():
            if isinstance(service, dict):
                for field in _RUNTIME_OWNER_FIELDS:
                    service.pop(field, None)
    return stable_spec, stable_services


def _decisions_key(tenant: str, project: str) -> str:
    """Build the OSS/S3 object key for a project's persisted decisions.

    Args:
        tenant (`str`):
            Tenant identifier (falls back to ``"default"`` when empty).
        project (`str`):
            Project identifier (falls back to ``"default"`` when empty).

    Returns:
        `str`:
            The object key, e.g. ``consensus/<tenant>/<project>/decisions.json``.
    """
    return _KEY_TEMPLATE.format(
        tenant=tenant or "default",
        project=project or "default",
    )


def _read_json(path: str) -> Any:
    """Read a JSON file, returning ``None`` on any failure.

    Args:
        path (`str`):
            Absolute path to the JSON file.

    Returns:
        `Any`:
            Parsed JSON value, or ``None`` if the file is missing or
            unreadable.
    """
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def _download_bytes(key: str) -> bytes | None:
    """Download an object's bytes from S3 or OSS (mirror of ``_upload_bytes``).

    Provider is chosen by the ``CLOUD_PROVIDER`` env var, matching the
    upload path in ``orchestration.container_orchestrator._upload_bytes``.
    A missing object (or any error) yields ``None`` — callers treat that
    as a cache miss and fall back to running the full roundtable.

    Args:
        key (`str`):
            The object key to fetch.

    Returns:
        `bytes | None`:
            Object bytes, or ``None`` on miss/error.
    """
    provider = os.environ.get("CLOUD_PROVIDER", "aws")
    bucket = os.environ.get("S3_BUCKET") or os.environ.get(
        "OSS_BUCKET_NAME", "",
    )
    if provider == "aliyun":
        try:
            import oss2  # type: ignore

            ak = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_ID", "")
            sk = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_SECRET", "")
            endpoint = os.environ.get(
                "OSS_ENDPOINT", "https://oss-cn-hangzhou.aliyuncs.com",
            )
            auth = oss2.Auth(ak, sk)
            bucket_obj = oss2.Bucket(auth, endpoint, bucket)
            return bucket_obj.get_object(key).read()
        except Exception as exc:  # noqa: BLE001 — miss == None by design
            logger.info(
                "consensus-memory: OSS get miss for %s: %s", key[:80], exc,
            )
            return None
    else:
        try:
            import boto3  # type: ignore

            s3 = boto3.client("s3")
            resp = s3.get_object(Bucket=bucket, Key=key)
            return resp["Body"].read()
        except Exception as exc:  # noqa: BLE001 — miss == None by design
            logger.info(
                "consensus-memory: S3 get miss for %s: %s", key[:80], exc,
            )
            return None


def save_consensus_decisions(
    tenant: str,
    project: str,
    consensus: dict[str, Any] | None,
    shared_dir: str,
    *,
    round_num: Any = None,
) -> bool:
    """Persist the consensus product for a project as one JSON blob.

    Bundles the ``project_spec`` (the consensus dict itself) together
    with the on-disk ``services.json`` and ``contracts/api_spec.json`` so
    a later round can reload the whole settled architecture at once.

    Args:
        tenant (`str`):
            Tenant identifier.
        project (`str`):
            Project identifier.
        consensus (`dict | None`):
            The consensus product (repos / api_contracts / shared_env /
            ...).  ``None`` or non-dict is a no-op.
        shared_dir (`str`):
            Path to ``/workspace/shared`` (source of services.json and
            contracts/api_spec.json).
        round_num (`Any`, optional):
            Round number recorded for provenance.

    Returns:
        `bool`:
            ``True`` if the blob was uploaded, ``False`` otherwise.
    """
    if not consensus or not isinstance(consensus, dict):
        return False
    stable_spec, stable_services = _strip_runtime_ownership(
        consensus,
        _read_json(os.path.join(shared_dir, "services.json")),
    )
    payload = {
        "project_spec": stable_spec,
        "services": stable_services,
        "contracts": _read_json(
            os.path.join(shared_dir, "contracts", "api_spec.json"),
        ),
        "round": round_num,
    }
    try:
        data = json.dumps(
            payload, ensure_ascii=False, indent=2,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        logger.warning(
            "consensus-memory: failed to serialise decisions: %s", exc,
        )
        return False

    # Lazy import to avoid a circular dependency at module load
    # (container_orchestrator imports this module).
    from orchestration.container_orchestrator import _upload_bytes

    key = _decisions_key(tenant, project)
    ok = _upload_bytes(key, data, "application/json")
    if ok:
        logger.info(
            "consensus-memory: saved decisions to %s (round=%s)",
            key, round_num,
        )
    return ok


def load_consensus_decisions(
    tenant: str,
    project: str,
) -> dict[str, Any] | None:
    """Load a project's previously persisted consensus decisions.

    Args:
        tenant (`str`):
            Tenant identifier.
        project (`str`):
            Project identifier.

    Returns:
        `dict | None`:
            The persisted blob (with ``project_spec`` / ``services`` /
            ``contracts`` / ``round`` keys), or ``None`` on a miss.
    """
    raw = _download_bytes(_decisions_key(tenant, project))
    if not raw or not raw.strip():
        return None
    try:
        decoded = json.loads(raw)
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        # Benign: treated as a cache miss (full roundtable runs) and the
        # blob is overwritten by this round's R3 save. INFO, not WARNING.
        logger.info(
            "consensus-memory: unreadable decisions blob for %s/%s "
            "(treated as miss, will be overwritten): %s",
            tenant, project, exc,
        )
        return None
    if not isinstance(decoded, dict):
        return None
    return decoded
