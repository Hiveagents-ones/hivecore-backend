"""Tests for ``upload_skill_bundle`` — P-G.5 prerequisite.

Pure OSS write helper, no Django ORM touch. Safe to call from inside
the ECI orchestrator container by the skill_creator_trigger pipeline.
"""
from __future__ import annotations

from unittest.mock import patch


def test_upload_skill_bundle_calls_upload_object_with_key_and_blob():
    """Pure OSS write — no ORM touch. P-G.5 prerequisite."""
    from orchestration.composer.skill_registry import upload_skill_bundle

    with patch(
        "orchestration.composer.skill_registry.upload_object",
        return_value=True,
    ) as mock_upload:
        ok = upload_skill_bundle(
            blob=b"fake-tarball-bytes",
            oss_key="skills/test-name/2026-05-15-001.tar.gz",
        )

    assert ok is True
    mock_upload.assert_called_once_with(
        "skills/test-name/2026-05-15-001.tar.gz", b"fake-tarball-bytes",
    )


def test_upload_skill_bundle_propagates_upload_failure():
    """Returns False when underlying upload_object reports failure."""
    from orchestration.composer.skill_registry import upload_skill_bundle

    with patch(
        "orchestration.composer.skill_registry.upload_object",
        return_value=False,
    ):
        ok = upload_skill_bundle(
            blob=b"x", oss_key="skills/x/v1.tar.gz",
        )
    assert ok is False


def test_upload_skill_bundle_symbol_exposed():
    """ECI safety smoke check — symbol must be importable from the
    module without dragging in ``execution.models`` / ORM setup.
    The mere import below would raise on ImproperlyConfigured if the
    helper accidentally referenced a Django model at module scope.
    """
    from orchestration.composer import skill_registry
    assert hasattr(skill_registry, "upload_skill_bundle")
