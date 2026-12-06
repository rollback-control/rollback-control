"""
Unified ParticipantAdapter Registry & Transport Security Policy ([0075], Claim 16).
Decouples CredentialHoldingGateway from simulator-specific `hasattr` dispatch branches
and enforces transport guardrails (TLS, bounded timeouts, and disabled implicit retries
and redirects for single-attempt/non-idempotent participant endpoints).
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any

from rollback_control.adapters.base import BaseAdapter


@dataclass(frozen=True)
class TransportPolicy:
    """Transport safety contract enforced on participant adapters ([0075])."""

    timeout_sec: float = 10.0
    require_tls: bool = True
    allow_implicit_retries: bool = False
    allow_redirects: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.timeout_sec, bool) or self.timeout_sec <= 0:
            raise ValueError(f"timeout_sec must be > 0, got {self.timeout_sec!r}")

    def validate_for_manifest(self, manifest: dict[str, Any]) -> tuple[bool, str]:
        """Validates transport settings against the participant's capability manifest."""
        caps = manifest.get("capabilities", {})
        is_idempotent = bool(caps.get("supports_idempotency_keys", False))
        if not is_idempotent:
            if self.allow_implicit_retries:
                return False, "IMPLICIT_RETRIES_FORBIDDEN_FOR_SINGLE_ATTEMPT"
            if self.allow_redirects:
                return False, "REDIRECTS_FORBIDDEN_FOR_SINGLE_ATTEMPT"
        return True, "OK"


class AdapterRegistry:
    """
    Thread-safe registry mapping `participant_id -> BaseAdapter` with manifest-validated
    TransportPolicy enforcement for CredentialHoldingGateway dispatch.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._adapters: dict[str, BaseAdapter] = {}
        self._policies: dict[str, TransportPolicy] = {}

    def register(
        self,
        adapter: BaseAdapter,
        transport_policy: TransportPolicy | None = None,
    ) -> None:
        if not isinstance(adapter, BaseAdapter):
            raise TypeError(f"Expected BaseAdapter instance, got {type(adapter).__name__}")
        policy = transport_policy or TransportPolicy()
        ok, reason = policy.validate_for_manifest(adapter.manifest)
        if not ok:
            raise ValueError(f"INVALID_TRANSPORT_POLICY for {adapter.participant_id}: {reason}")
        with self._lock:
            self._adapters[adapter.participant_id] = adapter
            self._policies[adapter.participant_id] = policy

    def unregister(self, participant_id: str) -> None:
        with self._lock:
            self._adapters.pop(participant_id, None)
            self._policies.pop(participant_id, None)

    def get(self, participant_id: str) -> BaseAdapter | None:
        with self._lock:
            return self._adapters.get(participant_id)

    def get_policy(self, participant_id: str) -> TransportPolicy | None:
        with self._lock:
            return self._policies.get(participant_id)

    def has(self, participant_id: str) -> bool:
        with self._lock:
            return participant_id in self._adapters

    def list_participants(self) -> list[str]:
        with self._lock:
            return sorted(self._adapters.keys())
