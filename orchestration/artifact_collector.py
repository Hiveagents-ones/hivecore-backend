# -*- coding: utf-8 -*-
"""Artifact Collector — download, merge, and upload multi-agent output.

Phase 3 of the A2A migration: collect code from each agent's container,
merge into a single delivery directory, and upload to S3.

Flow:
    1. Download tar.gz from each agent's /workspace/download endpoint
    2. Extract into per-agent subdirectories
    3. Merge into a single delivery tree (detect conflicts)
    4. Upload merged files to S3
"""
from __future__ import annotations

import io
import logging
import os
import shutil
import tarfile
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)


@dataclass
class MergeConflict:
    """Record of a file modified by multiple agents."""

    path: str
    agents: list[str]
    resolution: str = ""  # "last_wins" | "manual" | agent_id that won


@dataclass
class CollectionResult:
    """Result of collecting and merging artifacts from all agents."""

    success: bool = False
    merged_dir: str = ""
    files: list[dict[str, str]] = field(default_factory=list)
    conflicts: list[MergeConflict] = field(default_factory=list)
    s3_keys: dict[str, str] = field(default_factory=dict)
    agents_collected: int = 0
    agents_failed: int = 0
    error: str = ""


class ArtifactCollector:
    """Collect and merge code artifacts from multiple A2A agent containers.

    Each agent has a /workspace/download endpoint that returns a tar.gz
    of its delivery directory. This class downloads from all agents,
    merges into a single tree, and optionally uploads to S3.

    Args:
        http_timeout: Timeout in seconds for downloading from agents.
    """

    def __init__(self, http_timeout: float = 60) -> None:
        self.http_timeout = http_timeout

    async def collect_and_merge(
        self,
        agent_urls: dict[str, str],
        *,
        merge_strategy: str = "last_wins",
    ) -> CollectionResult:
        """Download artifacts from all agents, merge, return result.

        Args:
            agent_urls: Mapping of agent_id -> base URL.
                e.g. {"agent-backend": "http://10.0.1.5:8000", ...}
            merge_strategy: How to handle file conflicts.
                "last_wins": Later agent overwrites earlier (by dict order).
                "no_overlap": Fail on any conflict.

        Returns:
            CollectionResult with merged directory path and file list.
        """
        result = CollectionResult()
        work_dir = tempfile.mkdtemp(prefix="a2a-merge-")

        try:
            # 1. Download from each agent into per-agent subdirs
            agent_dirs: dict[str, str] = {}
            async with httpx.AsyncClient(timeout=self.http_timeout) as client:
                for agent_id, base_url in agent_urls.items():
                    agent_dir = os.path.join(work_dir, "agents", agent_id)
                    os.makedirs(agent_dir, exist_ok=True)

                    ok = await self._download_agent(
                        client, agent_id, base_url, agent_dir
                    )
                    if ok:
                        agent_dirs[agent_id] = agent_dir
                        result.agents_collected += 1
                    else:
                        result.agents_failed += 1

            if not agent_dirs:
                result.error = "No agents delivered any files"
                return result

            # 2. Merge into single tree
            merged_dir = os.path.join(work_dir, "merged")
            os.makedirs(merged_dir, exist_ok=True)

            conflicts = self._merge_dirs(
                agent_dirs, merged_dir, merge_strategy
            )
            result.conflicts = conflicts

            # 3. List merged files
            files = []
            for root, _, filenames in os.walk(merged_dir):
                for fname in filenames:
                    full = os.path.join(root, fname)
                    rel = os.path.relpath(full, merged_dir)
                    size = os.path.getsize(full)
                    files.append({"path": rel, "size": size})
            result.files = files

            result.merged_dir = merged_dir
            result.success = True

            logger.info(
                "Collected from %d agents: %d files, %d conflicts",
                result.agents_collected,
                len(files),
                len(conflicts),
            )

        except Exception as exc:
            logger.exception("Artifact collection failed")
            result.error = str(exc)

        return result

    async def upload_to_s3(
        self,
        result: CollectionResult,
        execution_round_id: str,
        tenant_id: str,
        project_id: str | int | None = None,
    ) -> dict[str, str]:
        """Upload merged files to S3.

        Args:
            result: CollectionResult from collect_and_merge().
            execution_round_id: UUID of the execution round.
            tenant_id: UUID of the tenant.
            project_id: Optional project ID.

        Returns:
            Dict mapping relative file path -> S3 key.
        """
        from execution.storage import (
            generate_s3_key,
            get_content_type_for_file,
            compute_content_hash,
            upload_to_s3,
        )

        if not result.success or not result.merged_dir:
            return {}

        s3_keys: dict[str, str] = {}
        for file_info in result.files:
            rel_path = file_info["path"]
            full_path = os.path.join(result.merged_dir, rel_path)

            try:
                with open(full_path, "rb") as f:
                    content = f.read()

                content_hash = compute_content_hash(content)
                s3_key = generate_s3_key(
                    execution_round_id=execution_round_id,
                    file_path=f"delivery/{rel_path}",
                    content_hash=content_hash,
                    tenant_id=tenant_id,
                    project_id=project_id,
                )

                content_type = get_content_type_for_file(rel_path)
                ok = upload_to_s3(content, s3_key, content_type)
                if ok:
                    s3_keys[rel_path] = s3_key

            except Exception as exc:
                logger.warning("Failed to upload %s: %s", rel_path, exc)

        result.s3_keys = s3_keys
        logger.info(
            "Uploaded %d/%d files to S3 for round %s",
            len(s3_keys),
            len(result.files),
            execution_round_id,
        )
        return s3_keys

    def cleanup(self, result: CollectionResult) -> None:
        """Remove temporary merge directory."""
        if result.merged_dir:
            parent = Path(result.merged_dir).parent
            if parent.name.startswith("a2a-merge-") or str(parent).startswith(
                tempfile.gettempdir()
            ):
                shutil.rmtree(parent, ignore_errors=True)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _download_agent(
        self,
        client: httpx.AsyncClient,
        agent_id: str,
        base_url: str,
        target_dir: str,
    ) -> bool:
        """Download and extract a single agent's delivery archive."""
        url = f"{base_url.rstrip('/')}/workspace/download"
        try:
            resp = await client.get(url)
            if resp.status_code == 404:
                logger.info("[%s] No delivery files (404)", agent_id)
                return False
            resp.raise_for_status()

            # Extract tar.gz
            buf = io.BytesIO(resp.content)
            with tarfile.open(fileobj=buf, mode="r:gz") as tar:
                # Security: filter out absolute paths and ..
                safe_members = [
                    m for m in tar.getmembers()
                    if not m.name.startswith("/")
                    and ".." not in m.name
                    and not m.name.startswith("\\")
                ]
                tar.extractall(target_dir, members=safe_members)

            file_count = len(safe_members)
            logger.info(
                "[%s] Downloaded %d files from %s",
                agent_id, file_count, url,
            )
            return file_count > 0

        except httpx.HTTPStatusError as exc:
            logger.warning(
                "[%s] Download failed: HTTP %d", agent_id, exc.response.status_code
            )
            return False
        except Exception as exc:
            logger.warning("[%s] Download failed: %s", agent_id, exc)
            return False

    def _merge_dirs(
        self,
        agent_dirs: dict[str, str],
        merged_dir: str,
        strategy: str,
    ) -> list[MergeConflict]:
        """Merge per-agent directories into a single tree.

        Returns list of conflicts encountered.
        """
        # Track which agent wrote each file
        file_owners: dict[str, list[str]] = {}
        conflicts: list[MergeConflict] = []

        for agent_id, src_dir in agent_dirs.items():
            for root, dirs, files in os.walk(src_dir):
                for fname in files:
                    src_path = os.path.join(root, fname)
                    rel_path = os.path.relpath(src_path, src_dir)
                    dst_path = os.path.join(merged_dir, rel_path)

                    # Track ownership
                    if rel_path not in file_owners:
                        file_owners[rel_path] = []
                    file_owners[rel_path].append(agent_id)

                    if strategy == "no_overlap" and os.path.exists(dst_path):
                        conflicts.append(
                            MergeConflict(
                                path=rel_path,
                                agents=file_owners[rel_path],
                                resolution="conflict",
                            )
                        )
                        continue

                    # Copy file (last_wins: later agent overwrites)
                    os.makedirs(os.path.dirname(dst_path), exist_ok=True)
                    shutil.copy2(src_path, dst_path)

        # Record conflicts for files written by multiple agents
        for path, agents in file_owners.items():
            if len(agents) > 1:
                existing = next(
                    (c for c in conflicts if c.path == path), None
                )
                if not existing:
                    conflicts.append(
                        MergeConflict(
                            path=path,
                            agents=agents,
                            resolution=f"last_wins:{agents[-1]}",
                        )
                    )

        return conflicts
