"""Fernet encrypt/decrypt for LLMConfig at-rest secrets.

Key is derived from ``settings.SECRET_KEY`` via SHA-256 (urlsafe-base64
of the digest). Rotating ``SECRET_KEY`` therefore makes all previously
stored ciphertexts unreadable; if the key must rotate, re-enter all
api_keys through the admin UI afterwards.
"""
from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet
from django.conf import settings


def _fernet() -> Fernet:
    digest = hashlib.sha256(settings.SECRET_KEY.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt(plain: str | None) -> bytes:
    if not plain:
        return b""
    return _fernet().encrypt(plain.encode())


def decrypt(blob: bytes | None) -> str:
    if not blob:
        return ""
    return _fernet().decrypt(bytes(blob)).decode()
