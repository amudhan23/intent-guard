"""ed25519 keys, signatures and API-key hashing."""
from __future__ import annotations

import base64
import hashlib
import secrets
from dataclasses import dataclass

from nacl.exceptions import BadSignatureError
from nacl.signing import SigningKey, VerifyKey


@dataclass(frozen=True)
class KeyPair:
    key_id: str
    private_b64: str  # 32-byte seed, base64
    public_b64: str   # 32-byte verify key, base64


def generate_keypair(key_id: str) -> KeyPair:
    sk = SigningKey.generate()
    return KeyPair(
        key_id=key_id,
        private_b64=base64.b64encode(bytes(sk)).decode(),
        public_b64=base64.b64encode(bytes(sk.verify_key)).decode(),
    )


def sign(private_b64: str, message: bytes) -> str:
    """Return 'ed25519:<base64 signature>' over message."""
    sk = SigningKey(base64.b64decode(private_b64))
    sig = sk.sign(message).signature
    return "ed25519:" + base64.b64encode(sig).decode()


def verify(public_b64: str, message: bytes, signature: str) -> bool:
    if not signature.startswith("ed25519:"):
        return False
    try:
        vk = VerifyKey(base64.b64decode(public_b64))
        vk.verify(message, base64.b64decode(signature[len("ed25519:"):]))
        return True
    except (BadSignatureError, ValueError):
        return False


def new_api_key(prefix: str = "ig") -> str:
    return f"{prefix}_{secrets.token_urlsafe(24)}"


def hash_api_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"
