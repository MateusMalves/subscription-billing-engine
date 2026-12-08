from __future__ import annotations

import hashlib
import secrets


def generate_api_key() -> str:
    """Plaintext key shown once at creation; only its hash is stored."""
    return "sk_live_" + secrets.token_urlsafe(32)


def hash_api_key(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()
