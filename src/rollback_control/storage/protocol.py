"""
StorageBackend Protocol and pluggable storage factory for rollback_control.
Decouples CoordinatorLedger, EvidenceVerifierRegistry, and CreditExposureManager
from SQLiteStorageEngine so optional multi-node backends (e.g. PostgreSQL 15+
with SERIALIZABLE transactions) can be plugged in without adding runtime
dependencies to local/offline SQLite execution.
"""

from __future__ import annotations

from collections.abc import Callable
from types import TracebackType
from typing import Any, Protocol, Self, runtime_checkable


@runtime_checkable
class StorageBackend(Protocol):
    """Authoritative transactional persistence contract for rollback_control."""

    def __enter__(self) -> Self: ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None: ...

    def close(self) -> None: ...

    # Registry & per-execution revisions
    def get_registry_state(self) -> dict[str, int]: ...

    def update_registry_state(self, **kwargs: Any) -> None: ...

    def get_execution_revisions(self, tenant_id: str, exec_id: str) -> dict[str, int]: ...

    def update_execution_revisions(
        self, tenant_id: str, exec_id: str, sim_time: int = 0, **kwargs: Any
    ) -> None: ...

    def advance_owner_epoch(
        self, tenant_id: str, exec_id: str, expected_epoch: int, sim_time: int
    ) -> tuple[bool, int]: ...

    # Executions, compiled plans & events
    def persist_execution(
        self,
        tenant_id: str,
        exec_id: str,
        policy_ver: str,
        auth_rev: int,
        evidence_rev: int,
        trust_epoch: int,
        sim_time: int,
        graph_rev: int = 1,
        policy_rev: int = 1,
        manifest_rev: int = 1,
        verifier_rev: int = 1,
        owner_epoch: int = 1,
        decision: str = "UNSET",
        confirmation_status: str = "UNCONFIRMED",
    ) -> None: ...

    def get_execution(self, tenant_id: str, exec_id: str) -> dict[str, Any] | None: ...

    def persist_compiled_plan(
        self,
        tenant_id: str,
        exec_id: str,
        graph_revision: int,
        policy_revision: int,
        manifest_revision: int,
        compilation_digest: str,
        plan_payload: dict[str, Any],
        sim_time: int,
    ) -> None: ...

    def atomic_persist_compiled_workflow(
        self,
        tenant_id: str,
        exec_id: str,
        graph_revision: int,
        policy_revision: int,
        manifest_revision: int,
        compilation_digest: str,
        plan_payload: dict[str, Any],
        obligations: list[dict[str, Any]],
        sim_time: int,
        preserve_existing_state: bool = False,
    ) -> dict[str, Any]: ...

    def get_latest_compiled_plan(
        self, tenant_id: str, exec_id: str
    ) -> dict[str, Any] | None: ...

    def get_dependency_obligation_constraints(
        self, tenant_id: str, exec_id: str, obligation_id: str
    ) -> dict[str, Any] | None: ...

    def append_event_log(
        self, sim_time: int, source: str, event: str, details: dict[str, Any]
    ) -> None: ...

    # Obligations & satisfaction links
    def persist_obligation(
        self,
        tenant_id: str,
        exec_id: str,
        obligation_id: str,
        ob_type: str,
        subject_scope: dict[str, Any],
        predicate_name: str,
        state: str,
        resolution_verifier: str,
        owner_id: str,
        version: int,
        sim_time: int,
        subject_set_digest: str = "",
        predecessor_id: str = "",
        successor_id: str = "",
        accepted_alternatives: list[str] | None = None,
        new_auth_revision: int | None = None,
        bump_auth_on_change: bool = False,
        preserve_existing_state: bool = False,
        original_obligation_id: str = "",
    ) -> int: ...

    def get_obligation(
        self, tenant_id: str, exec_id: str, obligation_id: str
    ) -> dict[str, Any] | None: ...

    def get_all_obligations(
        self, tenant_id: str, exec_id: str
    ) -> dict[str, dict[str, Any]]: ...

    def atomic_qualify_satisfaction_link(
        self,
        link: dict[str, Any],
        retained_obligation: dict[str, Any] | None,
        evidence_record: dict[str, Any] | None,
        sim_time: int,
    ) -> tuple[int, int]: ...

    def get_satisfaction_link(
        self,
        tenant_id: str,
        exec_id: str,
        edge_id: str,
        successor_occurrence_id: str | None = None,
    ) -> dict[str, Any] | None: ...

    # Gate 1, Gate 2 & outbox
    def atomic_gate1_transaction(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        token_id: str,
        token_revisions: dict[str, int],
        row: dict[str, Any],
        is_notification: bool,
        completion_requested: bool,
        is_financial_refund: bool,
        payment_id: str,
        refund_amount: int,
        params: dict[str, Any],
        sim_time: int,
        key_by_token: bool = False,
        require_initialized_exposure: bool = False,
        token_issuer: str = "COORDINATOR_AUTHORITY",
    ) -> dict[str, Any]: ...

    def atomic_gate2_claim(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        sim_time: int,
        disable_gate2_guards: bool = False,
    ) -> dict[str, Any]: ...

    def atomic_mark_dispatched(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        sim_time: int,
        *,
        remote_effect_state: str | None = None,
        outcome_state: str | None = None,
        consume_lot: bool = True,
        release_reservations: bool = False,
    ) -> dict[str, Any]: ...

    def update_outbox_state(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        new_state: str,
        claimed_at: int | None = None,
        dispatched_at: int | None = None,
        require_unclaimed: bool = False,
        remote_effect_state: str | None = None,
        recovery_state: str | None = None,
        outcome_state: str | None = None,
        increment_retry: bool = False,
    ) -> bool: ...

    def get_outbox_row(
        self, tenant_id: str, exec_id: str, occurrence_id: str
    ) -> dict[str, Any] | None: ...

    def get_claimed_outbox_row_for_participant(
        self,
        participant_id: str,
        operation: str | None = None,
        tenant_id: str | None = None,
        exec_id: str | None = None,
        occurrence_id: str | None = None,
        allow_unknown_retry: bool = False,
    ) -> dict[str, Any] | None: ...

    def list_outbox_occurrences(
        self, tenant_id: str, exec_id: str
    ) -> list[dict[str, Any]]: ...

    def is_token_consumed(
        self, token_id: str, issuer: str | None = None
    ) -> bool: ...

    # Durable verifier watermarks
    def get_verifier_watermark(
        self, participant_id: str, subject_key: str
    ) -> tuple[int, int]: ...

    def advance_verifier_watermark(
        self,
        participant_id: str,
        subject_key: str,
        observation_seq: int | None = None,
        owner_epoch: int | None = None,
        sim_time: int = 0,
    ) -> tuple[bool, str]: ...

    # Trust registry key revocation
    def is_signing_key_revoked(self, participant_id: str, key_id: str) -> bool: ...

    def revoke_signing_key(
        self,
        participant_id: str,
        key_id: str,
        reason: str = "",
        sim_time: int = 0,
    ) -> int: ...

    # Credit exposure & consumable evidence lots
    def persist_credit_exposure(
        self,
        resource_id: str,
        currency: str,
        max_allowable_credit: int,
        refund_pending: int,
        processor_refund_confirmed: int,
        retained_overlap_exposure: int,
        sim_time: int,
        tenant_id: str = "tenant_mkt",
        destination_scope: str = "default_customer_dest",
        policy_counted_issuer_exposure: int = 0,
        dispute_reconciliation_open: bool = False,
        shortfall_conflict: bool = False,
        processor_status: str = "NONE",
        trace_reference: dict[str, Any] | None = None,
        customer_credit_obligation_state: str = "OPEN",
        exposure_revision: int = 1,
    ) -> None: ...

    def get_credit_exposure(
        self,
        resource_id: str,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None,
    ) -> dict[str, Any] | None: ...

    def get_dispute_exposure_estimate(
        self, tenant_id: str, payment_id: str, dispute_id: str
    ) -> dict[str, Any] | None: ...

    def atomic_allocate_pending_refund(
        self,
        resource_id: str,
        amount: int,
        sim_time: int = 0,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None,
    ) -> tuple[bool, dict[str, Any] | None]: ...

    def atomic_confirm_processor_refund(
        self,
        resource_id: str,
        amount: int,
        trace_reference: dict[str, Any] | None = None,
        provider_status: str = "SUCCEEDED",
        sim_time: int = 0,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None,
        processor_refund_id: str | None = None,
    ) -> tuple[bool, dict[str, Any] | None]: ...

    def get_processor_refund_confirmation(
        self,
        tenant_id: str,
        processor_refund_id: str,
    ) -> dict[str, Any] | None: ...

    def atomic_record_issuer_dispute_overlap(
        self,
        resource_id: str,
        dispute_amount: int,
        sim_time: int = 0,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None,
    ) -> tuple[bool, dict[str, Any] | None]: ...

    def atomic_record_reversal_or_shortfall(
        self,
        resource_id: str,
        reduced_capacity: int,
        sim_time: int = 0,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None,
    ) -> dict[str, Any] | None: ...

    def atomic_mark_issuer_posting_resolved(
        self,
        resource_id: str,
        sim_time: int = 0,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None,
    ) -> tuple[bool, dict[str, Any] | None]: ...

    def persist_evidence_lot(self, lot: dict[str, Any], sim_time: int) -> None: ...

    def atomic_allocate_lot(
        self,
        allocation_id: str,
        lot_id: str,
        tenant_id: str,
        exec_id: str,
        obligation_id: str,
        successor_occurrence_id: str,
        quantity: int,
        sim_time: int,
    ) -> tuple[bool, str]: ...

    def atomic_increase_lot_allocation(
        self,
        allocation_id: str,
        delta_quantity: int,
        sim_time: int,
        tenant_id: str | None = None,
    ) -> tuple[bool, str]: ...

    def consume_lot_allocation(
        self, tenant_id: str, exec_id: str, occurrence_id: str, sim_time: int
    ) -> int: ...

    # Inverse plans, append-only evidence & atomic resolutions
    def persist_inverse_plan(self, plan: dict[str, Any]) -> None: ...

    def get_inverse_plan(self, plan_id: str) -> dict[str, Any] | None: ...

    def persist_effect_evidence(
        self, ev: dict[str, Any], advance_evidence_revision: bool = True
    ) -> int: ...

    def get_effect_evidence(self, evidence_id: str) -> dict[str, Any] | None: ...

    def next_observation_sequence(self, tenant_id: str, exec_id: str) -> int: ...

    def atomic_resolve_original_obligation(
        self,
        tenant_id: str,
        exec_id: str,
        obligation_id: str,
        verifier_id: str,
        evidence_record: dict[str, Any],
        sim_time: int,
    ) -> tuple[bool, str | None, int, int]: ...

    def atomic_record_dispute_notification(
        self,
        tenant_id: str,
        exec_id: str,
        payment_id: str,
        dispute_id: str,
        dispute_amount: int,
        currency: str,
        obligation_id: str,
        subject_set_digest: str,
        evidence_record: dict[str, Any],
        sim_time: int,
    ) -> tuple[int, int]: ...

    def atomic_resolve_customer_credit(
        self,
        tenant_id: str,
        exec_id: str,
        payment_id: str,
        currency: str,
        destination_scope: str,
        obligation_id: str,
        subject_set_digest: str,
        evidence_record: dict[str, Any],
        sim_time: int,
    ) -> tuple[bool, str | None, int, int]: ...


StorageBackendFactory = Callable[[str], StorageBackend]
_BACKEND_REGISTRY: dict[str, StorageBackendFactory] = {}


def register_storage_backend(scheme: str, factory: StorageBackendFactory) -> None:
    """Registers a custom StorageBackend factory for a URI scheme (e.g. 'postgresql', 'postgres')."""
    normalized = scheme.strip().lower().rstrip(":/")
    if not normalized:
        raise ValueError("Storage backend scheme must be a non-empty string")
    _BACKEND_REGISTRY[normalized] = factory


def unregister_storage_backend(scheme: str) -> None:
    """Removes a previously registered custom StorageBackend factory."""
    normalized = scheme.strip().lower().rstrip(":/")
    _BACKEND_REGISTRY.pop(normalized, None)


def create_storage_engine(dsn: str = ":memory:") -> StorageBackend:
    """
    Creates a StorageBackend from a SQLite path/URI or a registered URI scheme.
    Defaults to built-in zero-dependency SQLiteStorageEngine for ':memory:', local paths,
    'file:...', and 'sqlite:///...' URIs.
    """
    if not isinstance(dsn, str) or not dsn.strip():
        raise ValueError("Storage DSN must be a non-empty string")

    if "://" in dsn:
        scheme, remainder = dsn.split("://", 1)
        scheme_lc = scheme.strip().lower()
        if scheme_lc in _BACKEND_REGISTRY:
            return _BACKEND_REGISTRY[scheme_lc](dsn)
        if scheme_lc == "sqlite":
            from rollback_control.storage.sqlite_engine import SQLiteStorageEngine

            path_part = remainder.removeprefix("/")
            return SQLiteStorageEngine(path_part or ":memory:")
        if scheme_lc in ("postgresql", "postgres"):
            raise ImportError(
                "No PostgreSQL StorageBackend is registered. Register a PostgresStorageEngine via "
                "register_storage_backend('postgresql', factory) or use built-in SQLite (':memory:' or file path)."
            )
        raise ValueError(f"Unsupported storage DSN scheme: '{scheme_lc}'")

    from rollback_control.storage.sqlite_engine import SQLiteStorageEngine

    return SQLiteStorageEngine(dsn)
