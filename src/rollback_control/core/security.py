"""
Cryptographic signer protocols and zero-dependency HMAC key provider for
rollback_control evidence verification and token authentication ([0045]-[0046]).
Allows production deployments to plug in KMS/HSM or asymmetric (Ed25519/ECDSA)
signers without adding third-party dependencies to the core package.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
from typing import Protocol, runtime_checkable


@runtime_checkable
class EvidenceSigner(Protocol):
    """Pluggable cryptographic signing and verification contract for participant evidence."""

    @property
    def algorithm(self) -> str: ...

    def has_key(self, key_id: str) -> bool: ...

    def sign(self, key_id: str, payload: bytes) -> str: ...

    def verify(self, key_id: str, payload: bytes, signature: str) -> bool: ...


class HMACKeyProvider:
    """
    Zero-dependency thread-safe HMAC-SHA256 signer holding per-key secrets.
    Generates unpredictable 256-bit CSPRNG secrets for any unregistered key ID
    unless explicit secrets are injected by the deployment.
    """

    def __init__(self, key_secrets: dict[str, bytes] | None = None):
        self._lock = threading.RLock()
        self._key_secrets: dict[str, bytes] = {
            kid: bytes(secret) for kid, secret in (key_secrets or {}).items()
        }

    @property
    def algorithm(self) -> str:
        return "HMAC-SHA256"

    @property
    def key_secrets(self) -> dict[str, bytes]:
        """Exposes internal secret mapping for test/restart secret-sharing parity."""
        return self._key_secrets

    def ensure_key(self, key_id: str, secret: bytes | None = None) -> bytes:
        with self._lock:
            if key_id not in self._key_secrets:
                self._key_secrets[key_id] = (
                    bytes(secret) if secret is not None else secrets.token_bytes(32)
                )
            return self._key_secrets[key_id]

    def register_key(self, key_id: str, secret: bytes) -> None:
        if not isinstance(key_id, str) or not key_id.strip():
            raise ValueError("key_id must be a non-empty string")
        raw = bytes(secret)
        if not raw:
            raise ValueError("secret must be non-empty bytes")
        with self._lock:
            self._key_secrets[key_id] = raw

    def has_key(self, key_id: str) -> bool:
        with self._lock:
            return key_id in self._key_secrets

    def sign(self, key_id: str, payload: bytes) -> str:
        with self._lock:
            secret = self._key_secrets.get(key_id)
        if secret is None:
            raise ValueError(f"UNREGISTERED_SIGNING_KEY_SECRET: {key_id}")
        return hmac.new(secret, payload, hashlib.sha256).hexdigest()

    def verify(self, key_id: str, payload: bytes, signature: str) -> bool:
        if not isinstance(signature, str) or not signature:
            return False
        with self._lock:
            secret = self._key_secrets.get(key_id)
        if secret is None:
            return False
        expected = hmac.new(secret, payload, hashlib.sha256).hexdigest()
        return hmac.compare_digest(signature, expected)
