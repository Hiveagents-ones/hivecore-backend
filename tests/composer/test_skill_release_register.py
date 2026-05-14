from __future__ import annotations
from unittest.mock import patch

import pytest

from execution.models import SkillRelease
from orchestration.composer.skill_registry import register_skill_release


@pytest.mark.django_db
def test_register_skill_release_uploads_and_persists():
    blob = b"\x1f\x8b\x08fake tar"  # 不需要真 tar,只是字节
    sha = "deadbeef" * 8

    # We patch the module-level alias rebound by the `from backend.cloud_storage import upload_object`
    # at the top of skill_registry.py. If upload_object is ever moved to a lazy import inside
    # register_skill_release, update this patch target accordingly (or patch the source instead).
    with patch(
        "orchestration.composer.skill_registry.upload_object",
        return_value=True,
    ) as up:
        rel = register_skill_release(
            name="frontend-react",
            version="2026-05-14-001",
            tarball=blob,
            sha256_hex=sha,
            hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
            hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
            for_templates=["code-frontend"],
            description="LLM-distilled React knowledge",
        )

    up.assert_called_once()
    key = up.call_args.args[0]
    assert key == "skills/frontend-react/2026-05-14-001.tar.gz"
    assert up.call_args.args[1] == blob

    assert SkillRelease.objects.filter(pk=rel.pk).exists()
    assert rel.tier == SkillRelease.Tier.BETA  # default
    assert rel.is_current is False
    assert rel.sha256 == sha  # D4 — 专门列


@pytest.mark.django_db
def test_register_skill_release_rolls_back_on_upload_failure():
    with patch(
        "orchestration.composer.skill_registry.upload_object",
        return_value=False,
    ):
        with pytest.raises(RuntimeError, match="OSS upload failed"):
            register_skill_release(
                name="x", version="v1",
                tarball=b"x", sha256_hex="0" * 64,
                hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
                hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
            )
    assert SkillRelease.objects.filter(name="x", version="v1").count() == 0


def test_register_skill_release_rejects_short_sha256():
    with pytest.raises(ValueError, match="64-character"):
        register_skill_release(
            name="x", version="v1",
            tarball=b"x",
            sha256_hex="abc",  # too short
            hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
            hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
        )


def test_register_skill_release_rejects_nonhex_sha256():
    with pytest.raises(ValueError, match="64-character"):
        register_skill_release(
            name="x", version="v1",
            tarball=b"x",
            sha256_hex="g" * 64,  # non-hex (length OK)
            hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
            hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
        )
