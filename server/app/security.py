"""Password hashing and token helpers (stdlib only)."""
from __future__ import annotations

import hashlib
import hmac
import secrets

_ITERATIONS = 120_000


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _ITERATIONS)
    return f"pbkdf2_sha256${_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iterations, salt_hex, digest_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations)
        )
        return hmac.compare_digest(digest.hex(), digest_hex)
    except Exception:
        return False


def new_token() -> str:
    return secrets.token_urlsafe(32)


AVATAR_COLORS = [
    "#2B8CFF",
    "#6C5CE7",
    "#00B894",
    "#E17055",
    "#E84393",
    "#0984E3",
    "#FDCB6E",
    "#00CEC9",
]


def pick_avatar_color(username: str) -> str:
    return AVATAR_COLORS[sum(ord(c) for c in username) % len(AVATAR_COLORS)]
