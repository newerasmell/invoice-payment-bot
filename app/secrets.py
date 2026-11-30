"""Encryption for secrets stored in the database (bank tokens, bot token, API keys, 2FA
seeds). The key is derived from SECRETS_KEY (or, if that is not set, SESSION_SECRET), which
lives only in the server environment, so a copy of the database alone reveals nothing."""

import base64
import hashlib
import logging
import os

from cryptography.fernet import Fernet, InvalidToken

log = logging.getLogger(__name__)
_DEV_KEY = "development-only-not-secret"


class SecretError(Exception):
    """A stored secret can't be decrypted (the server key changed)."""


def _master() -> str:
    key = os.environ.get("SECRETS_KEY") or os.environ.get("SESSION_SECRET")
    if not key:
        log.warning("SECRETS_KEY/SESSION_SECRET not set: secrets use a development key")
        return _DEV_KEY
    return key


def _fernet() -> Fernet:
    digest = hashlib.sha256(b"ledgerhand-secrets-v1:" + _master().encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def decrypt(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken as e:
        raise SecretError("stored secret can't be read: the server key changed") from e


def mask(value: str | None) -> str:
    """For display: never the secret itself."""
    if not value:
        return ""
    return "••••" + value[-4:] if len(value) > 8 else "••••"
