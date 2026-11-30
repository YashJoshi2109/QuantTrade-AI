"""Encrypt/decrypt linked-account credentials at rest.

Keys come from settings.LINKED_TOKEN_KEYS (comma-separated Fernet keys; the
first encrypts, all decrypt). Keys are re-read on every call so rotation and
test monkeypatching take effect. Plaintext is never logged.
"""
from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from app.config import settings


class LinkedCryptoError(Exception):
    """Raised when keys are missing/invalid or a token cannot be decrypted."""


def _fernet() -> MultiFernet:
    keys = [k.strip() for k in (settings.LINKED_TOKEN_KEYS or "").split(",") if k.strip()]
    if not keys:
        raise LinkedCryptoError("LINKED_TOKEN_KEYS is not configured")
    try:
        return MultiFernet([Fernet(k) for k in keys])
    except (ValueError, TypeError) as exc:
        raise LinkedCryptoError("LINKED_TOKEN_KEYS contains an invalid Fernet key") from exc


def seal(plaintext: str) -> str:
    return _fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")


def open_(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeError) as exc:
        raise LinkedCryptoError("could not decrypt token") from exc


def keys_valid() -> bool:
    """True when LINKED_TOKEN_KEYS holds at least one key and every key parses."""
    try:
        _fernet()
    except LinkedCryptoError:
        return False
    return True
