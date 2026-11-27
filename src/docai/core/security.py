"""API key generation and hashing.

Keys look like ``dai_<8-char prefix>_<32-char secret>``. Only a SHA-256 hash is stored;
the prefix is kept in clear text so keys can be identified in logs and the dashboard.
SHA-256 (not bcrypt) is appropriate here because keys are 190+ bits of randomness, and
lookups must be fast on every request.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass

PREFIX = "dai"


@dataclass
class NewKey:
    plaintext: str
    prefix: str
    hash: str


def hash_key(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode()).hexdigest()


def generate_key() -> NewKey:
    prefix = secrets.token_hex(4)
    plaintext = f"{PREFIX}_{prefix}_{secrets.token_urlsafe(24)}"
    return NewKey(plaintext, prefix, hash_key(plaintext))


def key_from_plaintext(plaintext: str) -> NewKey:
    parts = plaintext.split("_")
    prefix = parts[1] if len(parts) >= 3 and parts[0] == PREFIX else plaintext[:8]
    return NewKey(plaintext, prefix[:16], hash_key(plaintext))


def new_webhook_secret() -> str:
    return "whsec_" + secrets.token_hex(24)
