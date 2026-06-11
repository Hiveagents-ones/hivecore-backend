"""Artifact uploader tests (Phase C Task 10)."""
import os
import tempfile
import pytest
from unittest.mock import patch, MagicMock


def test_upload_file_returns_oss_key_and_signed_url(tmp_path):
    from orchestration.preview_builder.artifact_uploader import (
        upload_file,
    )

    f = tmp_path / "review.html"
    f.write_text("<html>preview</html>")

    with patch(
        'orchestration.preview_builder.artifact_uploader._oss_put',
    ) as mock_put, patch(
        'orchestration.preview_builder.artifact_uploader._oss_sign',
    ) as mock_sign, patch(
        'orchestration.preview_builder.artifact_uploader._oss_exists',
        return_value=False,
    ):
        mock_sign.return_value = ('https://signed.example/x', None)
        result = upload_file(
            local_path=str(f),
            tenant_id='tenant-1',
            skill_name='foo',
            artifact_kind='review',
        )

    mock_put.assert_called_once()
    put_key = mock_put.call_args[0][0]
    assert put_key.startswith('tenant-1/foo/')
    assert put_key.endswith('.html')
    assert result['oss_key'].startswith('tenant-1/foo/')
    assert result['url'] == 'https://signed.example/x'


def test_upload_file_sha1_prevents_duplicate_upload(tmp_path):
    from orchestration.preview_builder.artifact_uploader import (
        upload_file,
    )

    f = tmp_path / "x.html"
    f.write_text("same content")

    with patch(
        'orchestration.preview_builder.artifact_uploader._oss_exists',
        return_value=True,
    ) as mock_exists, patch(
        'orchestration.preview_builder.artifact_uploader._oss_put',
    ) as mock_put, patch(
        'orchestration.preview_builder.artifact_uploader._oss_sign',
        return_value=('https://signed/x', None),
    ):
        upload_file(
            local_path=str(f),
            tenant_id='t', skill_name='s', artifact_kind='review',
        )
    # exists → skip put
    mock_put.assert_not_called()


def test_sign_existing_key_with_24h_default():
    from orchestration.preview_builder.artifact_uploader import (
        sign_existing_key,
    )
    with patch(
        'orchestration.preview_builder.artifact_uploader._oss_sign',
    ) as mock_sign:
        mock_sign.return_value = ('https://signed', None)
        sign_existing_key('tenant-1/foo/review-abc.html')
        # default ttl 24 * 3600 = 86400 seconds
        assert mock_sign.call_args.kwargs['expires_seconds'] == 86400
