"""Symmetric encryption of secrets at rest, keyed from ``SECRET_KEY``.

A Fernet key is a 32-byte urlsafe-base64 string. We derive it deterministically
from the application ``SECRET_KEY`` so tokens survive restarts and stay secret
as long as ``SECRET_KEY`` is secret.
"""
from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken


def _fernet(secret_key: str) -> Fernet:
    if not secret_key:
        raise ValueError("SECRET_KEY is required to encrypt secrets at rest.")
    digest = hashlib.sha256(secret_key.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_text(secret_key: str, plaintext: str) -> str:
    """Encrypt ``plaintext``; returns a Fernet token (str)."""
    if not plaintext:
        return ""
    return _fernet(secret_key).encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt_text(secret_key: str, token: str) -> str:
    """Decrypt a Fernet token produced by :func:`encrypt_text`."""
    if not token:
        return ""
    try:
        return _fernet(secret_key).decrypt(token.encode("utf-8")).decode("utf-8")
    except (InvalidToken, ValueError):
        return ""


def mask_secret(value: str) -> str:
    """Human-readable "configured / not set" marker; never the raw value."""
    return "configured" if value else "not set"
