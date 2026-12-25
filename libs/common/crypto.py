"""Encryption of merchant webhook secrets at rest (Fernet = AES-128-CBC + HMAC)."""

from __future__ import annotations

from cryptography.fernet import Fernet


def encrypt_secret(plaintext: str, key: str) -> str:
    return Fernet(key.encode()).encrypt(plaintext.encode()).decode()


def decrypt_secret(token: str, key: str) -> str:
    return Fernet(key.encode()).decrypt(token.encode()).decode()
