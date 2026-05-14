"""Tests for fetch_skill_bundle + install_skill_bundle (Task A.3)."""
from __future__ import annotations

import io
import os
import tarfile
import tempfile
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


@pytest.mark.django_db
def test_install_skill_bundle_missing_returns_false():
    """未注册的 skill 应返回 False 而不抛异常。"""
    with tempfile.TemporaryDirectory() as dest:
        result = install_skill_bundle(name="no-such-skill", dest_dir=dest)
    assert result is False
