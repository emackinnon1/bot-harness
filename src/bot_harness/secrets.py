"""Fernet-based encryption for stored credentials.

The master key lives only in `.env` (`HARNESS_MASTER_KEY`). If it is lost,
stored secrets are unrecoverable by design. Generate one with
`bot-harness secrets init`.
"""

from __future__ import annotations

import os
import secrets as _secrets

from cryptography.fernet import Fernet, InvalidToken


class SecretsError(RuntimeError):
    pass


def generate_master_key() -> str:
    """Return a fresh urlsafe-base64 Fernet key."""
    return Fernet.generate_key().decode()


def _fernet(master_key: str) -> Fernet:
    if not master_key:
        raise SecretsError(
            "HARNESS_MASTER_KEY is not set; run `bot-harness secrets init`"
        )
    try:
        return Fernet(master_key.encode())
    except (ValueError, TypeError) as exc:
        raise SecretsError(f"invalid HARNESS_MASTER_KEY: {exc}") from exc


def encrypt_value(plaintext: str | None, master_key: str) -> str | None:
    """Encrypt a secret; None/empty passes through unchanged."""
    if not plaintext:
        return None
    return _fernet(master_key).encrypt(plaintext.encode()).decode()


def decrypt_value(ciphertext: str | None, master_key: str) -> str | None:
    """Decrypt a stored secret. Returns None for empty input."""
    if not ciphertext:
        return None
    try:
        return _fernet(master_key).decrypt(ciphertext.encode()).decode()
    except InvalidToken as exc:
        raise SecretsError("decryption failed: wrong master key or corrupt data") from exc


def mask(value: str | None) -> str:
    """Display-safe representation of a secret."""
    if not value:
        return "-"
    return "••••••••"


def random_password(length: int = 20) -> str:
    """Generate a strong password for new accounts."""
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789!@#$%^&*"
    return "".join(_secrets.choice(alphabet) for _ in range(length))


def random_username(base: str, length: int = 6) -> str:
    """Generate a username suggestion from a base word."""
    suffix = "".join(_secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(length))
    return f"{base.lower()}{suffix}"


def is_valid_key(key: str) -> bool:
    try:
        Fernet(key.encode())
        return True
    except (ValueError, TypeError):
        return False


def key_from_env() -> str:
    return os.environ.get("HARNESS_MASTER_KEY", "")
