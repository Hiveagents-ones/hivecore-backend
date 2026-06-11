"""Tests for the extracted OSS pre-signed GET URL helper."""
from unittest.mock import MagicMock, patch

import pytest


def test_sign_get_url_returns_https_url_with_signature():
    """Returned URL should be https, point at the configured bucket+endpoint, and include a signature query."""
    from orchestration._oss_signing import sign_get_url

    fake_bucket = MagicMock()
    fake_bucket.sign_url.return_value = (
        'https://test-hives.oss-cn-hangzhou.aliyuncs.com/skills/foo/v1.tar.gz'
        '?Expires=1700000000&OSSAccessKeyId=AKxxx&Signature=abc%3D'
    )
    with patch(
        'orchestration._oss_signing._get_oss_bucket',
        return_value=fake_bucket,
    ):
        url = sign_get_url('skills/foo/v1.tar.gz', expires_seconds=3600)

    assert url.startswith('https://')
    assert 'Signature=' in url
    assert 'OSSAccessKeyId=' in url
    fake_bucket.sign_url.assert_called_once()
    call_args = fake_bucket.sign_url.call_args
    assert call_args.args[0] == 'GET'
    assert call_args.args[1] == 'skills/foo/v1.tar.gz'
    assert call_args.args[2] == 3600


def test_sign_get_url_raises_on_empty_key():
    from orchestration._oss_signing import sign_get_url
    with pytest.raises(ValueError, match='oss_key'):
        sign_get_url('', expires_seconds=3600)


def test_sign_get_url_raises_on_whitespace_key():
    from orchestration._oss_signing import sign_get_url
    with pytest.raises(ValueError, match='oss_key'):
        sign_get_url('   ', expires_seconds=3600)


def test_sign_get_url_propagates_oss2_error_on_bad_creds(monkeypatch):
    """When the underlying oss2 client raises (e.g. malformed creds, network
    error during construction), the helper must let the exception propagate
    rather than swallow it.  The caller (tasks.py) has its own try/except
    fallback that depends on seeing the original exception.
    """
    from orchestration import _oss_signing

    def _boom(*_a, **_kw):
        raise RuntimeError('simulated oss2 failure (bad creds)')

    monkeypatch.delenv('ALIBABA_CLOUD_ACCESS_KEY_ID', raising=False)
    monkeypatch.delenv('ALIBABA_CLOUD_ACCESS_KEY_SECRET', raising=False)
    monkeypatch.setattr(_oss_signing, '_get_oss_bucket', _boom)
    with pytest.raises(RuntimeError, match='simulated oss2 failure'):
        _oss_signing.sign_get_url('some/key.tar.gz', expires_seconds=60)
