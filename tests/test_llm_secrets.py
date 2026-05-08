"""Tests for Fernet encryption helpers used by LLMConfig."""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings_test")

import django  # noqa: E402

django.setup()

from django.test import override_settings  # noqa: E402

from api._llm_secrets import decrypt, encrypt  # noqa: E402


def test_encrypt_decrypt_roundtrip():
    plain = "sk-abcdef-1234"
    blob = encrypt(plain)
    assert isinstance(blob, bytes)
    assert blob != plain.encode()
    assert decrypt(blob) == plain


def test_decrypt_empty_returns_empty():
    assert decrypt(b"") == ""
    assert decrypt(None) == ""


def test_encrypt_empty_returns_empty_bytes():
    assert encrypt("") == b""
    assert encrypt(None) == b""


def test_different_secret_key_cannot_decrypt():
    with override_settings(SECRET_KEY="key-A-padding-padding-padding"):
        blob = encrypt("payload")
    with override_settings(SECRET_KEY="key-B-padding-padding-padding"):
        with pytest.raises(Exception):
            decrypt(blob)
