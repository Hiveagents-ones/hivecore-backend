"""Tests for fetch_skill_bundle + install_skill_bundle (Task A.3)."""
from __future__ import annotations

import io
import os
import tarfile
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from execution.models import SkillRelease
from orchestration.composer.skill_registry import fetch_skill_bundle, install_skill_bundle


@pytest.mark.django_db
def test_fetch_skill_bundle_returns_current_production():
    SkillRelease.objects.create(
        name="x", version="v1", oss_key="skills/x/v1.tar.gz",
        tier=SkillRelease.Tier.PRODUCTION, is_current=True,
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
    )
    SkillRelease.objects.create(
        name="x", version="v0", oss_key="skills/x/v0.tar.gz",
        tier=SkillRelease.Tier.PRODUCTION, is_current=False,
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
    )
    with patch(
        "orchestration.composer.skill_registry.download_object",
        return_value=b"tarball-bytes",
    ) as dl:
        blob = fetch_skill_bundle("x")
    assert blob == b"tarball-bytes"
    dl.assert_called_once_with("skills/x/v1.tar.gz")


@pytest.mark.django_db
def test_fetch_skill_bundle_missing_returns_none():
    blob = fetch_skill_bundle("does-not-exist")
    assert blob is None


@pytest.mark.django_db
def test_fetch_skill_bundle_beta_tier():
    SkillRelease.objects.create(
        name="x", version="vBeta", oss_key="skills/x/vBeta.tar.gz",
        tier=SkillRelease.Tier.BETA, is_current=True,
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
    )
    with patch(
        "orchestration.composer.skill_registry.download_object",
        return_value=b"beta-bytes",
    ):
        blob = fetch_skill_bundle("x", tier="beta")
    assert blob == b"beta-bytes"


@pytest.mark.django_db
def test_install_skill_bundle_extracts_to_dest():
    """install_skill_bundle 应把 tarball 解压到 dest_dir/name/ 下。"""
    # 构造一个最小合法 tarball
    buf = io.BytesIO()
    import gzip as _gzip
    with _gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w|") as tar:
            info = tarfile.TarInfo(name="SKILL.md")
            data = b"# test skill"
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    blob = buf.getvalue()

    SkillRelease.objects.create(
        name="myskill", version="v1", oss_key="skills/myskill/v1.tar.gz",
        tier=SkillRelease.Tier.PRODUCTION, is_current=True,
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
    )
    with patch(
        "orchestration.composer.skill_registry.download_object",
        return_value=blob,
    ):
        with tempfile.TemporaryDirectory() as dest:
            result = install_skill_bundle(name="myskill", dest_dir=dest)
            assert result is True
            extracted = os.path.join(dest, "myskill", "SKILL.md")
            assert os.path.exists(extracted)
            # M-5: assert content, not just existence
            assert Path(extracted).read_text() == "# test skill"


@pytest.mark.django_db
def test_install_skill_bundle_missing_returns_false():
    """未注册的 skill 应返回 False 而不抛异常。"""
    with tempfile.TemporaryDirectory() as dest:
        result = install_skill_bundle(name="no-such-skill", dest_dir=dest)
    assert result is False


# ---------------------------------------------------------------------------
# I-1: sha256 integrity verification
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_fetch_skill_bundle_sha256_mismatch_returns_none():
    """If the downloaded blob's sha256 differs from the registered
    sha256, fetch returns None to signal corruption / mis-upload."""
    SkillRelease.objects.create(
        name="bad", version="v1", oss_key="skills/bad/v1.tar.gz",
        sha256="a" * 64,  # expected
        tier=SkillRelease.Tier.PRODUCTION, is_current=True,
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
    )
    with patch(
        "orchestration.composer.skill_registry.download_object",
        return_value=b"not-matching",  # sha != "a"*64
    ):
        assert fetch_skill_bundle("bad") is None


@pytest.mark.django_db
def test_fetch_skill_bundle_skips_verification_when_sha_empty():
    """Pre-migration rows (sha256='') skip verification and return
    the blob as-is, preserving backward compat."""
    SkillRelease.objects.create(
        name="legacy", version="v0", oss_key="skills/legacy/v0.tar.gz",
        sha256="",  # pre-A.0 row
        tier=SkillRelease.Tier.PRODUCTION, is_current=True,
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
    )
    with patch(
        "orchestration.composer.skill_registry.download_object",
        return_value=b"any-bytes",
    ):
        assert fetch_skill_bundle("legacy") == b"any-bytes"


# ---------------------------------------------------------------------------
# I-2: extract guard — corrupt tarball returns False
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_install_skill_bundle_returns_false_on_corrupt_tarball(tmp_path):
    """A malformed tar.gz blob makes tarfile.open raise; install
    must catch and return False rather than propagating."""
    SkillRelease.objects.create(
        name="bad", version="v1", oss_key="skills/bad/v1.tar.gz",
        sha256="",  # skip integrity check
        tier=SkillRelease.Tier.PRODUCTION, is_current=True,
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
    )
    with patch(
        "orchestration.composer.skill_registry.download_object",
        return_value=b"this is not a tarball",
    ):
        assert install_skill_bundle(name="bad", dest_dir=str(tmp_path)) is False


# ---------------------------------------------------------------------------
# I-3: stale content cleared on reinstall
# ---------------------------------------------------------------------------

@pytest.mark.django_db
def test_install_skill_bundle_clears_stale_content(tmp_path):
    """An install fully replaces any prior content at dest_dir/{name}/."""
    # Pre-existing stale file
    stale_dir = tmp_path / "demo"
    stale_dir.mkdir()
    (stale_dir / "OLD_FILE.md").write_text("should be removed")

    # Build a fresh tarball containing only NEW_FILE.md
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = b"fresh"
        info = tarfile.TarInfo(name="NEW_FILE.md")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    tarball = buf.getvalue()

    SkillRelease.objects.create(
        name="demo", version="v1", oss_key="skills/demo/v1.tar.gz",
        sha256="",  # skip integrity check
        tier=SkillRelease.Tier.PRODUCTION, is_current=True,
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
    )
    with patch(
        "orchestration.composer.skill_registry.download_object",
        return_value=tarball,
    ):
        assert install_skill_bundle(name="demo", dest_dir=str(tmp_path)) is True

    assert not (tmp_path / "demo" / "OLD_FILE.md").exists()
    assert (tmp_path / "demo" / "NEW_FILE.md").read_text() == "fresh"
