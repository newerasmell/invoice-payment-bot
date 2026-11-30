"""Admin sign-in: per-person accounts with scrypt-hashed passwords and optional TOTP 2FA
(RFC 6238, compatible with Google Authenticator, 1Password, Authy...)."""

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote

MIN_PASSWORD = 10


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(digest).decode()


def check_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_b64, digest_b64 = stored.split("$")
    except ValueError:
        return False
    if scheme != "scrypt":
        return False
    salt, expected = base64.b64decode(salt_b64), base64.b64decode(digest_b64)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return hmac.compare_digest(digest, expected)


def password_problem(password: str) -> str | None:
    if len(password) < MIN_PASSWORD:
        return f"At least {MIN_PASSWORD} characters"
    if password.lower() == password or not any(c.isdigit() for c in password):
        return "Use upper and lower case letters and at least one digit"
    return None


def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _code(secret: str, counter: int) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = mac[-1] & 0x0F
    value = struct.unpack(">I", mac[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{value % 1_000_000:06d}"


def totp_now(secret: str, at: float | None = None) -> str:
    return _code(secret, int((at or time.time()) // 30))


def verify_totp(secret: str, code: str, at: float | None = None) -> bool:
    """Accepts the current 30-second code and one step either side (clock drift)."""
    code = "".join(ch for ch in code if ch.isdigit())
    if len(code) != 6:
        return False
    step = int((at or time.time()) // 30)
    return any(hmac.compare_digest(_code(secret, step + d), code) for d in (-1, 0, 1))


def totp_uri(secret: str, email: str, issuer: str = "Ledgerhand") -> str:
    return (
        f"otpauth://totp/{quote(issuer)}:{quote(email)}?secret={secret}"
        f"&issuer={quote(issuer)}&digits=6&period=30"
    )


def totp_qr_svg(uri: str) -> str:
    import segno

    return segno.make(uri, error="m").svg_inline(scale=5, dark="#101828", light="#ffffff")
