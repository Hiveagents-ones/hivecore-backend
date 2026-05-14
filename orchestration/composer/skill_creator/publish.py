"""End-to-end Skill Wizard backend entrypoint.

Glues SkillsCreator (creates bundle dir from materials) → pack →
register, returning a persisted SkillRelease.

This is the single function called by the Skill Wizard API endpoint
once the user uploads materials and clicks "publish".
"""
from __future__ import annotations

import logging
import os
import shutil
from typing import Any

from orchestration.composer.skill_creator.creator import (
    CreatorMetadata,
    Material,
)
from orchestration.composer.skill_registry import (
    pack_skill_bundle,
    register_skill_release,
)

logger = logging.getLogger(__name__)


def create_and_publish_skill(
    *,
    creator: Any,
    materials: list[Material],
    metadata: CreatorMetadata,
    version: str,
    workdir: str,
    created_by_tenant=None,
    cleanup: bool = True,
) -> "SkillRelease":
    """Create a skill bundle from materials and publish it to OSS+DB.

    Args:
        creator:
            A ``SkillsCreator`` instance (production: built from
            real LLM client; tests: ``MagicMock``).
        materials (`list[Material]`):
            Markdown-normalised user uploads (via ``material_parser``).
        metadata (`CreatorMetadata`):
            Skill identity + hivecore tags.
        version (`str`):
            Release version (D1).
        workdir (`str`):
            Writable directory where SkillsCreator writes the bundle
            dir ``{name}/``.  Only the inner ``{name}/`` is removed
            on success when ``cleanup=True``; the workdir itself is
            the caller's responsibility — typically a per-publish
            ``tempfile.TemporaryDirectory()`` that the caller cleans
            up after this function returns.
        created_by_tenant:
            Authoring tenant FK, or None for platform skills.
        cleanup (`bool`, optional):
            Remove ``workdir/{name}/`` after publish.  Defaults True.

    Returns:
        `SkillRelease`:
            The newly-registered row, ``is_current=False``.
            Caller may chain ``rel.promote()`` to make it default.
    """
    bundle_dir: str | None = None
    try:
        bundle_dir = creator.create_bundle(
            materials=materials,
            metadata=metadata,
            output_root=workdir,
        )
        blob, sha = pack_skill_bundle(bundle_dir)
        rel = register_skill_release(
            name=metadata.name,
            version=version,
            tarball=blob,
            sha256_hex=sha,
            hivecore_type=metadata.hivecore_type,
            hivecore_tier=metadata.hivecore_tier,
            for_templates=metadata.intended_templates,
            description=metadata.description_hint,  # intentional: hint becomes the registry description
            created_by_tenant=created_by_tenant,
        )
    finally:
        if cleanup and bundle_dir and os.path.isdir(bundle_dir):
            shutil.rmtree(bundle_dir, ignore_errors=True)
    logger.info(
        "[skills-creator] published %s@%s (sha=%s, %d bytes)",
        rel.name,
        rel.version,
        sha[:8],
        len(blob),
    )
    return rel
